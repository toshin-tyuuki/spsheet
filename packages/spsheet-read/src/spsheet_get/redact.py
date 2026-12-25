"""Field-aware redaction for AI-facing compact structure output."""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import re
from collections import Counter

from . import formula, pivot, syntax
from .grid_read import GRID_EXTRACTION_STATES

# Pseudonym shapes, defined once where the labels are generated. Three
# families share the spellings but not the meaning:
#
# - Keyed labels (``Pseudonyms``): a book label is 10 hex digits and a
#   sheet/named-range label is 24 hex digits, keyed by the project, so the
#   same label means the same book/tab/range in every document of the
#   project. A ten-digit label is still keyed when every digit is numeric
#   (``<spreadsheet-0123456789>``): hex digits include digits.
# - Numbered labels: a per-document sequence (``<spreadsheet-1>``,
#   ``シート1``) minted without a key. Numbering restarts in each document,
#   so the same numbered label in two documents names different things and
#   must never be merged across documents.
# - Loose shapes: any hex suffix. Validating a recorded label from a past
#   document accepts the loose shape; only the keyed widths prove that a
#   label is project-stable.
BOOK_LABEL_SIZE = 10
SHEET_LABEL_SIZE = 24
NAMED_RANGE_LABEL_SIZE = 24

KEYED_BOOK_PSEUDONYM = re.compile(r"<spreadsheet-[0-9a-f]{10}>")
BOOK_PSEUDONYM = re.compile(r"<spreadsheet-[0-9a-f]+>")
KEYED_SHEET_PSEUDONYM = re.compile(r"シート_[0-9a-f]{24}")
SHEET_PSEUDONYM = re.compile(r"シート_.+")
KEYED_NAMED_RANGE_PSEUDONYM = re.compile(r"名前付き範囲_[0-9a-f]{24}")
NAMED_RANGE_PSEUDONYM = re.compile(r"名前付き範囲_.+")
BOOK_FOLDER_NAME = re.compile(r"spreadsheet-[0-9a-f]{10}")


def is_book_pseudonym(value) -> bool:
    """Whether *value* carries the loose book-label shape (keyed or numbered)."""
    return isinstance(value, str) and BOOK_PSEUDONYM.fullmatch(value) is not None


def is_keyed_book_pseudonym(value) -> bool:
    """Whether *value* is a project-stable keyed book label (10 hex digits)."""
    return isinstance(value, str) and KEYED_BOOK_PSEUDONYM.fullmatch(value) is not None


def is_sheet_pseudonym(value) -> bool:
    """Whether *value* carries the loose sheet-label shape (``シート_…``)."""
    return isinstance(value, str) and SHEET_PSEUDONYM.fullmatch(value) is not None


def is_keyed_sheet_pseudonym(value) -> bool:
    """Whether *value* is a project-stable keyed sheet label (24 hex digits)."""
    return isinstance(value, str) and KEYED_SHEET_PSEUDONYM.fullmatch(value) is not None


def is_named_range_pseudonym(value) -> bool:
    """Whether *value* carries the loose named-range shape (``名前付き範囲_…``)."""
    return isinstance(value, str) and NAMED_RANGE_PSEUDONYM.fullmatch(value) is not None


def is_keyed_named_range_pseudonym(value) -> bool:
    """Whether *value* is a project-stable keyed named-range label (24 hex digits)."""
    return isinstance(value, str) and KEYED_NAMED_RANGE_PSEUDONYM.fullmatch(value) is not None


def numbered_book_pseudonym(index: int) -> str:
    """Document-local book label for *index* (1-based), minted without a key."""
    return f"<spreadsheet-{index}>"


def numbered_sheet_pseudonym(index: int) -> str:
    """Document-local sheet label for *index* (1-based), minted without a key."""
    return f"シート{index}"


def numbered_named_range_pseudonym(index: int) -> str:
    """Document-local named-range label for *index* (1-based), minted without a key."""
    return f"名前付き範囲{index}"


def book_label_folder_name(label: str) -> str:
    """Shared folder name for a book label: the label without its brackets."""
    if not is_book_pseudonym(label):
        raise ValueError("ブック仮名ではありません．")
    return label[1:-1]


def is_book_folder_name(value) -> bool:
    """Whether *value* is a shared folder name (a keyed label without brackets)."""
    return isinstance(value, str) and BOOK_FOLDER_NAME.fullmatch(value) is not None


class Pseudonyms:
    """Stable labels for one project: the same spreadsheet, tab or named range always gets the same label.

    Labels are keyed hashes. Without the project's key, which stays with the executor, a label
    cannot be checked against a guessed name, and the same name in another project gets another label.
    """

    def __init__(self, key: bytes):
        self.key = key
        self.index = {}
        self.updated = set()

    def _digest(self, *parts: str, size: int = BOOK_LABEL_SIZE) -> str:
        message = "\0".join(parts).encode("utf-8")
        return hmac.new(self.key, message, hashlib.sha256).hexdigest()[:size]

    def spreadsheet(self, spreadsheet_id: str) -> str:
        return f"<spreadsheet-{self._digest('spreadsheet', spreadsheet_id)}>"

    def remember(self, book, data):
        """Replace one book's lookup table. Persist neither names nor raw IDs.

        Without a "named_ranges" key, as when only cells were read, the known named ranges stay.
        """
        slot = self._digest("index", book, size=32)
        lookup = {}
        for kind, rows, field, prefix in (
            ("sheet", data.get("sheets", []), "sheet_id", "シート"),
            ("named", data.get("named_ranges", []), "namedRangeId", "名前付き範囲"),
        ):
            ids = Counter(
                row[field] for row in rows if isinstance(row, dict) and isinstance(row.get(field), (int, str))
            )
            for row in rows:
                if not isinstance(row, dict) or not isinstance(row.get("name"), str):
                    continue
                name, ident = row["name"], row.get(field)
                valid = type(ident) is int and ident >= 0 if kind == "sheet" else isinstance(ident, str) and bool(ident)
                basis = ("id", str(ident)) if valid and ids[ident] == 1 else ("name", name)
                label_size = SHEET_LABEL_SIZE if kind == "sheet" else NAMED_RANGE_LABEL_SIZE
                label = prefix + "_" + self._digest(kind, book, *basis, size=label_size)
                for mode, value in (("exact", name), ("fold", formula.normalized_name(name))):
                    key = self._digest(kind, mode, value, size=32)
                    lookup[key] = label if key not in lookup else None
        if "named_ranges" not in data:
            # An ambiguous name (None) does not tell its kind. A kept one for a tab stays unresolved, as if absent.
            kept = {k: v for k, v in self.index.get(slot, {}).items() if v is None or is_named_range_pseudonym(v)}
            lookup = kept | lookup
        self.index[slot] = lookup
        self.updated.add(slot)

    def resolve(self, book, kind, name):
        lookup = self.index.get(self._digest("index", book, size=32), {})
        exact = self._digest(kind, "exact", name, size=32)
        if exact in lookup:
            return lookup[exact]
        return lookup.get(self._digest(kind, "fold", formula.normalized_name(name), size=32))

    def sheet(self, spreadsheet_id: str, title: str) -> str:
        return self.resolve(spreadsheet_id, "sheet", title) or (
            f"〈未解決シート_{self._digest('unknown-sheet', spreadsheet_id, title)}〉"
        )

    def named_range(self, spreadsheet_id: str, name: str) -> str:
        return self.resolve(spreadsheet_id, "named", name) or (
            f"〈未解決名前付き範囲_{self._digest('unknown-range', spreadsheet_id, name)}〉"
        )

    def text(self, kind: str, value: str) -> str:
        """Equal hidden values share a label; the label says nothing else about the value."""
        return self._digest("text", kind, value, size=8)

    def cell_value(self, group: str, value_type: str, value) -> str:
        """Return the same project-scoped label for an exact typed value across spreadsheets."""
        encoded = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)
        digest = hmac.new(self.key, f"cell\0{group}\0{value_type}\0{encoded}".encode(), hashlib.sha256).digest()[:12]
        return base64.b32encode(digest).decode("ascii").rstrip("=")


HIDDEN = "=〈数式を非開示〉"
# What stands for a hidden name or value in shared files; a sheet proposal must not write these. The marks
# a person may well type (〈不明〉, 〈コメント〉, シート1, 表1) are left out: they cannot be told apart.
HIDDEN_MARK = re.compile(
    r"〈(?:秘密|除いた対象のID|伏せ字|数式を非開示|パス|クエリ|仮名\d+|[A-Z2-7]{20}"
    r"|未解決(?:シート|名前付き範囲)_[^〉]*|(?:文字列|テキスト|正規表現|ファイルID|スクリプトID)_[^〉]*)〉"
    r"|<spreadsheet-(?:\d+|[0-9a-f]{6,})>|(?:シート|名前付き範囲)_[0-9a-f]{12,}|(?<!\w)(?:sheet|range)_ref(?!\w)"
)
_PUNCTUATION = re.compile(r"[\s=():,;\\{}\[\].&^%]*")
_PREFIX = {"table": "表", "column": "項目", "attribute": "属性", "function": "関数", "name": "識別子"}


class ReferenceNames:
    """Lookup for references in formulas and ranges, preserving the original spelling."""

    def __init__(self, names, book, kind):
        self.names, self.book, self.kind = names, book, kind

    def get(self, key):
        if self.book and isinstance(key, str):
            return self.names.resolve(self.book, self.kind, key)
        return None


class Aliases:
    """Pseudonyms shared by every formula of one spreadsheet: one name, one pseudonym.

    A table can also be written bare (=SUM(orders)), so tables and other names
    share one namespace; the first use decides whether it reads 表 or 識別子.
    """

    def __init__(self):
        self.known = {}
        self.counts = {}

    def __call__(self, role, key):
        space = "name" if role == "table" else role
        if (space, key) not in self.known:
            self.counts[role] = self.counts.get(role, 0) + 1
            self.known[space, key] = f"{_PREFIX[role]}{self.counts[role]}"
        return self.known[space, key]


def _formula(value, sheets, names, decimal_comma=False, aliases=None):
    if not isinstance(value, str):
        return HIDDEN
    analysis = formula.analyze(value, decimal_comma)
    if analysis.warnings:
        return HIDDEN
    aliases = aliases if aliases is not None else Aliases()
    variables = {}  # scoped to one formula: the key is a declaration's offset
    out, cursor = [], 0
    for token, role, key in formula.roles(analysis):
        gap = value[cursor : token.start_pos]
        if not _PUNCTUATION.fullmatch(gap):
            return HIDDEN
        out.append(gap)
        if role == "syntax":
            label = None
            if token.type in {"COL", "COL_START"}:
                prev_char = value[: token.start_pos].rstrip()[-1:]
                if prev_char != "!":
                    label = names.get(
                        str(token) if isinstance(names, ReferenceNames) else formula.normalized_name(token)
                    )
            if label and not token.startswith("$"):
                replacement = label
            else:
                replacement = token.upper() if token.type == "NAME" else token
        elif role == "literal":
            replacement = '"〈伏せ字〉"'
        elif role == "sheet":
            title = sheets.get(key) or "sheet_ref"
            replacement = syntax.format_sheet_prefix(title, token.startswith("'"))
        elif role == "variable":
            replacement = variables.setdefault(key, f"変数{len(variables) + 1}")
        elif role in _PREFIX:
            # Table columns, attributes and tables correlate by name with the
            # table metadata below, so their alias keys are folded the same
            # way on both sides instead of comparing raw spellings.
            alias_key = formula.normalized_name(key) if role in {"column", "attribute", "table"} else key
            replacement = (
                role == "name" and names.get(str(token) if isinstance(names, ReferenceNames) else key)
            ) or aliases(role, alias_key)
        else:
            return HIDDEN
        out.append(replacement)
        cursor = token.end_pos
    tail = value[cursor:]
    return "".join(out) + tail if _PUNCTUATION.fullmatch(tail) else HIDDEN


def _ranges(value, sheets):
    if isinstance(value, str) and value.startswith("'") and value.endswith("'"):
        parsed = syntax.parse_sheet_prefix(value + "!")
        return (sheets.get(parsed[0]) or "sheet_ref") if parsed is not None else "range_ref"
    if isinstance(value, str):
        coord = value.rsplit("!", 1)[-1]
        if re.fullmatch(
            r"[A-Z]{1,3}[1-9][0-9]*(?::[A-Z]{1,3}[1-9][0-9]*)?|[A-Z]{1,3}:[A-Z]{1,3}|[1-9][0-9]*:[1-9][0-9]*", coord
        ):
            if coord == value:
                return coord
            parsed = syntax.parse_sheet_prefix(value[: -len(coord)])
            if parsed is not None:
                return (sheets.get(parsed[0]) or "sheet_ref") + "!" + coord
    return "range_ref"


def _import_ref(ref):
    ident = ref.get("spreadsheet_id")
    if not is_book_pseudonym(ident):
        ident = None
    return {"spreadsheet_id": ident, "resolved": bool(ref.get("resolved") and ident)}


def _visual_format(value: dict) -> dict:
    """Retain visual style fields only; strip custom numberFormat patterns and links."""
    visual = {
        k: value[k]
        for k in (
            "backgroundColor",
            "backgroundColorStyle",
            "horizontalAlignment",
            "verticalAlignment",
            "wrapStrategy",
            "textRotation",
            "textDirection",
            "padding",
            "borders",
        )
        if k in value
    }
    number = value.get("numberFormat")
    if isinstance(number, dict) and "type" in number:
        visual["numberFormat"] = {"type": number["type"]}
    text = value.get("textFormat")
    if isinstance(text, dict):
        visual["textFormat"] = {
            k: text[k]
            for k in (
                "bold",
                "italic",
                "strikethrough",
                "underline",
                "fontFamily",
                "fontSize",
                "foregroundColor",
                "foregroundColorStyle",
            )
            if k in text
        }
    return visual


def _safe_filter_obj(item: dict, sheet_names, *, is_view: bool = False) -> dict:
    safe = {}
    if is_view:
        if "filter_view_id" in item:
            safe["filter_view_id"] = item["filter_view_id"]
        if item.get("title"):
            safe["title"] = "〈伏せ字〉"
        if isinstance(item.get("namedRangeId"), str) and item["namedRangeId"]:
            safe["namedRangeId"] = item["namedRangeId"]
    if "range" in item:
        safe["range"] = _ranges(item["range"], sheet_names)
    if isinstance(item.get("sort_specs"), list) and item["sort_specs"]:
        safe["sort_specs"] = [
            {k: s[k] for k in ("dimension_index", "sort_order") if k in s}
            for s in item["sort_specs"]
            if isinstance(s, dict)
        ]
    if isinstance(item.get("filter_specs"), list) and item["filter_specs"]:
        safe["filter_specs"] = [
            {k: s[k] for k in ("column_index", "condition_type") if k in s}
            for s in item["filter_specs"]
            if isinstance(s, dict)
        ]
    return safe


def _safe_theme(theme: dict) -> dict:
    safe = {}
    if isinstance(theme.get("primaryFontFamily"), str) and theme["primaryFontFamily"]:
        safe["primaryFontFamily"] = theme["primaryFontFamily"]
    if isinstance(theme.get("themeColors"), list):
        safe["themeColors"] = [
            {k: item[k] for k in ("colorType", "color") if k in item}
            for item in theme["themeColors"]
            if isinstance(item, dict)
        ]
    return safe


def _safe_dim_metadata(meta: dict) -> dict:
    safe = {}
    for key in ("hidden_by_user", "hidden_by_filter"):
        if isinstance(meta.get(key), list) and meta[key]:
            safe[key] = [x for x in meta[key] if isinstance(x, str)]
    if isinstance(meta.get("pixel_sizes"), list) and meta["pixel_sizes"]:
        safe["pixel_sizes"] = [
            {"size": item["size"], "ranges": [r for r in item["ranges"] if isinstance(r, str)]}
            for item in meta["pixel_sizes"]
            if isinstance(item, dict) and type(item.get("size")) is int and isinstance(item.get("ranges"), list)
        ]
    return safe


def _settings(values, sheets, names, decimal_comma, aliases):
    """Mask compact-v2 validation/formatting constants, retaining structure."""
    if not isinstance(values, list):
        return []
    out = []
    for item in values:
        if not isinstance(item, dict):
            continue
        safe = {}
        for key, value in item.items():
            if key == "ranges" and isinstance(value, list):
                safe[key] = [_ranges(v, sheets) for v in value]
            elif key == "values" and isinstance(value, list):
                safe[key] = [
                    {"relative_date": v["relative_date"]}
                    if isinstance(v, dict) and "relative_date" in v
                    else _formula(v, sheets, names, decimal_comma, aliases)
                    if item.get("type") != "ONE_OF_LIST" and isinstance(v, str) and v.startswith("=")
                    else "〈伏せ字〉"
                    for v in value
                ]
            elif key == "input_message":
                if value:
                    safe[key] = "〈伏せ字〉"
            elif key == "format":
                # Formatting can contain links and custom text; retain visual style only.
                if isinstance(value, dict):
                    safe[key] = _visual_format(value)
            elif key == "gradient" and isinstance(value, dict):
                safe[key] = {
                    point: {"type": spec["type"]}
                    for point, spec in value.items()
                    if point in {"minpoint", "midpoint", "maxpoint"} and isinstance(spec, dict) and "type" in spec
                }
            elif key in {"type", "strict", "dropdown", "relative_date"}:
                safe[key] = value
            # Unknown extension fields are dropped in limited mode.
        out.append(safe)
    return out


def _safe_setting_dependencies(values, sheets):
    """setting_dependencies with every level type-checked before it is read.

    A recorded entry whose location, sheets or imports hold the wrong type
    (a string where a list belongs, a null location, and so on) must not
    crash the limited rendering or leak through as repeated placeholder
    entries; the malformed parts are dropped instead.
    """
    out = []
    for item in values:
        if not isinstance(item, dict):
            continue
        deps = item.get("dependencies")
        if not isinstance(deps, dict):
            continue
        location = {}
        raw_location = item.get("location")
        if isinstance(raw_location, dict):
            if type(raw_location.get("conditional_format_index")) is int:
                location["conditional_format_index"] = raw_location["conditional_format_index"]
            ranges = raw_location.get("validation_ranges")
            if isinstance(ranges, list):
                location["validation_ranges"] = [_ranges(v, sheets) for v in ranges]
        dep_sheets = deps.get("sheets")
        raw_resolution = deps.get("resolution")
        resolution = (
            raw_resolution
            if isinstance(raw_resolution, str) and raw_resolution in {"Resolved", "Ambiguous", "Unresolved", "Dynamic"}
            else "Unresolved"
        )
        raw_status = deps.get("parse_status")
        parse_status = (
            raw_status
            if isinstance(raw_status, str) and raw_status in {"parsed", "invalid", "unsupported", "ambiguous"}
            else "unsupported"
        )
        imports = deps.get("imports")
        out.append(
            {
                "location": location,
                "dependencies": {
                    "sheets": [sheets.get(s) or "sheet_ref" for s in dep_sheets if isinstance(s, str)]
                    if isinstance(dep_sheets, list)
                    else [],
                    "imports": [_import_ref(ref) for ref in imports if isinstance(ref, dict)]
                    if isinstance(imports, list)
                    else [],
                    "dynamic": bool(deps.get("dynamic")),
                    "unparsed": bool(deps.get("unparsed")),
                    "resolution": resolution,
                    "parse_status": parse_status,
                },
            }
        )
    return out


def _safe_charts(values, sheet_names):
    out = []
    for item in values:
        if not isinstance(item, dict):
            continue
        safe = {}
        if type(item.get("chart_id")) is int:
            safe["chart_id"] = item["chart_id"]
        if isinstance(item.get("kind"), str) and item["kind"]:
            safe["kind"] = item["kind"]
        for key in ("title", "subtitle"):
            if isinstance(item.get(key), str) and item[key]:
                safe[key] = "〈伏せ字〉"
        if isinstance(item.get("legend_position"), str) and item["legend_position"]:
            safe["legend_position"] = item["legend_position"]
        for key in ("domain_axis_titles", "series_axis_titles"):
            if isinstance(item.get(key), list) and item[key]:
                safe[key] = ["〈伏せ字〉" for text in item[key] if isinstance(text, str)]
        if isinstance(item.get("sources"), list) and item["sources"]:
            safe["sources"] = [_ranges(source, sheet_names) for source in item["sources"]]
        if "anchor" in item:
            safe["anchor"] = _ranges(item["anchor"], sheet_names)
        if safe:
            out.append(safe)
    return out


def _safe_banded_ranges(values, sheet_names):
    out = []
    for item in values:
        if not isinstance(item, dict):
            continue
        safe = {}
        banding_id = item.get("banded_range_id")
        if type(banding_id) is int:
            safe["banded_range_id"] = banding_id
        if "range" in item:
            safe["range"] = _ranges(item["range"], sheet_names)
        for key in ("row_properties", "column_properties"):
            props = item.get(key)
            if not isinstance(props, dict):
                continue
            cleaned = {}
            for name, style in props.items():
                if name in (
                    "headerColorStyle",
                    "firstBandColorStyle",
                    "secondBandColorStyle",
                    "footerColorStyle",
                ) and isinstance(style, dict):
                    color = {k: style[k] for k in ("rgbColor", "themeColor") if k in style}
                    if color:
                        cleaned[name] = color
            if cleaned:
                safe[key] = cleaned
        if safe:
            out.append(safe)
    return out


def limited(document: dict, dialects=(), pseudonyms: Pseudonyms | None = None) -> dict:
    """Return a compact structure with authored labels and constants masked.

    This is deliberately schema-aware: unexpected fields are dropped instead of
    being recursively copied into the AI-facing document.

    With the project's pseudonyms, spreadsheets, tabs and named ranges get labels that stay the same
    across extractions and match those in shared Apps Script sources. Without them, labels are
    numbered in order within this document.
    """
    from .structure import mask_ids

    real_ids = [s.get("spreadsheet_id") if isinstance(s, dict) else None for s in document.get("spreadsheets", [])]
    result = mask_ids({"unfollowed_import_ids": [], **document}, label=pseudonyms.spreadsheet if pseudonyms else None)
    safe_result = {"format_version": result.get("format_version", 2)}
    if "extracted_at_utc" in result:
        safe_result["extracted_at_utc"] = result["extracted_at_utc"]
    spreadsheets = []
    for index, spreadsheet in enumerate(result.get("spreadsheets", [])):
        decimal_comma = dialects[index] if index < len(dialects) else None  # None: locale unknown
        if not isinstance(spreadsheet, dict):
            continue
        sheets = spreadsheet.get("sheets", [])
        if not isinstance(sheets, list):
            sheets = []
        book = real_ids[index] if index < len(real_ids) and isinstance(real_ids[index], str) else None
        keyed = pseudonyms is not None and book is not None

        if keyed:
            pseudonyms.remember(book, document["spreadsheets"][index])

        ranges = [n for n in spreadsheet.get("named_ranges", []) if isinstance(n, dict)]
        if keyed:
            sheet_names = ReferenceNames(pseudonyms, book, "sheet")
            named = ReferenceNames(pseudonyms, book, "named")
        else:
            sheet_names = {
                s["name"]: numbered_sheet_pseudonym(i)
                for i, s in enumerate(sheets, 1)
                if isinstance(s, dict) and isinstance(s.get("name"), str)
            }
            named = {}
            collisions = set()
            for i, n in enumerate(ranges, 1):
                if isinstance(n.get("name"), str):
                    key = formula.normalized_name(n["name"])
                    if key in named:
                        collisions.add(key)
                    else:
                        named[key] = numbered_named_range_pseudonym(i)
            for key in collisions:
                named.pop(key, None)
        range_labels = [named.get(n.get("name")) if keyed else None for n in ranges]
        aliases = Aliases()
        out = {"spreadsheet_id": spreadsheet.get("spreadsheet_id"), "title": "スプレッドシート"}
        for key in ("locale", "time_zone", "auto_recalc"):
            if isinstance(spreadsheet.get(key), str) and spreadsheet[key]:
                out[key] = spreadsheet[key]
        if isinstance(spreadsheet.get("default_format"), dict):
            visual = _visual_format(spreadsheet["default_format"])
            if visual:
                out["default_format"] = visual
        if isinstance(spreadsheet.get("theme"), dict):
            safe_theme = _safe_theme(spreadsheet["theme"])
            if safe_theme:
                out["theme"] = safe_theme
        if isinstance(spreadsheet.get("overview"), list):
            overview = []
            for i, item in enumerate(spreadsheet["overview"], 1):
                if not isinstance(item, dict):
                    continue
                row = {
                    k: item[k]
                    for k in (
                        "sheet_id",
                        "rows",
                        "cols",
                        "formula_groups",
                        "formula_cells",
                        "error_cells",
                        "imports",
                        "dynamic_cells",
                        "unparsed_cells",
                        "unresolved_cells",
                        "ambiguous_cells",
                    )
                    if k in item
                }
                row["sheet"] = sheet_names.get(item.get("sheet")) or numbered_sheet_pseudonym(i)
                if isinstance(item.get("refers_to"), list):
                    row["refers_to"] = [sheet_names.get(x) or "sheet_ref" for x in item["refers_to"]]
                overview.append(row)
            out["overview"] = overview
        if isinstance(spreadsheet.get("named_ranges"), list):
            safe_named = []
            for i, (n, label) in enumerate(zip(ranges, range_labels), 1):
                entry = {
                    "name": label or numbered_named_range_pseudonym(i),
                    "range": _ranges(n.get("range"), sheet_names),
                }
                if isinstance(n.get("namedRangeId"), str) and n["namedRangeId"]:
                    entry["namedRangeId"] = n["namedRangeId"]
                safe_named.append(entry)
            out["named_ranges"] = safe_named

        safe_sheets = []
        for i, sheet in enumerate(sheets, 1):
            if not isinstance(sheet, dict):
                continue
            safe = {"name": sheet_names.get(sheet.get("name")) or numbered_sheet_pseudonym(i)}
            if "pivot_tables" in sheet:
                safe["pivot_tables"] = [pivot.record(item) for item in sheet["pivot_tables"]]
            if "format_ranges" in sheet:
                safe["format_ranges"] = [
                    a
                    for a in sheet["format_ranges"]
                    if isinstance(a, str) and re.fullmatch(r"[A-Z]+[0-9]+:[A-Z]+[0-9]+", a)
                ]
            if "grid_extraction" in sheet:
                status = sheet["grid_extraction"]
                safe["grid_extraction"] = (
                    "metadata_only_unknown_type"
                    if status == "not available for this sheet type"
                    else status
                    if status in GRID_EXTRACTION_STATES
                    else "unavailable_grid_state"
                )
            for key in (
                "sheet_id",
                "rows",
                "cols",
                "hidden",
                "type",
                "frozen_rows",
                "frozen_cols",
                "right_to_left",
                "tab_color",
                "hide_gridlines",
            ):
                if key in sheet:
                    safe[key] = sheet[key]
            for key in ("formulas", "errors", "dependencies", "dynamic_references", "formula_analysis_issues"):
                values = sheet.get(key)
                if not isinstance(values, list):
                    continue
                entries = []
                for entry in values:
                    if isinstance(entry, str):
                        if key == "dynamic_references" and re.fullmatch(r"[A-Z]{1,3}[1-9][0-9]*", entry):
                            entries.append(entry)
                        continue
                    if not isinstance(entry, dict):
                        continue
                    item = {}
                    for field in (
                        "count",
                        "ranges",
                        "ranges_omitted",
                        "by_column",
                        "type",
                        "cell",
                        "unparsed",
                        "warnings",
                        "formula",
                        "resolution",
                        "classification",
                    ):
                        if field not in entry:
                            continue
                        val = entry[field]
                        if field == "formula":
                            val = _formula(val, sheet_names, named, decimal_comma, aliases)
                        elif field == "ranges" and isinstance(val, list):
                            val = [_ranges(x, sheet_names) for x in val]
                        elif field == "warnings":
                            # A function name is no secret, and dependencies tells the causes apart by it.
                            val = val if isinstance(val, list) else []
                            val = [x if x in ("IMPORTRANGE", "INDIRECT", "OFFSET") else "解析情報" for x in val]
                        elif field == "resolution":
                            val = val if val in {"Resolved", "Ambiguous", "Unresolved", "Dynamic"} else "Unresolved"
                        elif field == "classification":
                            val = val if val in {"parsed", "invalid", "unsupported", "ambiguous"} else "unsupported"
                        item[field] = val
                    if "reference" in entry:
                        ref = entry["reference"]
                        if isinstance(ref, dict):
                            item["reference"] = _import_ref(ref)
                        elif isinstance(ref, str):
                            item["reference"] = sheet_names.get(ref) or "sheet_ref"
                    entries.append(item)
                if entries:
                    safe[key] = entries
            for key in ("data_validations", "conditional_formats", "cell_formats"):
                if key in sheet:
                    safe[key] = _settings(sheet[key], sheet_names, named, decimal_comma, aliases)
            if isinstance(sheet.get("merges"), list) and sheet["merges"]:
                safe["merges"] = [_ranges(r, sheet_names) for r in sheet["merges"]]
            if isinstance(sheet.get("protected_ranges"), list) and sheet["protected_ranges"]:
                safe_prot = []
                for item in sheet["protected_ranges"]:
                    if not isinstance(item, dict):
                        continue
                    entry = {}
                    for k in ("protectedRangeId", "namedRangeId", "warning_only", "requesting_user_can_edit"):
                        if k in item:
                            entry[k] = item[k]
                    if "range" in item:
                        entry["range"] = _ranges(item["range"], sheet_names)
                    if isinstance(item.get("unprotected_ranges"), list) and item["unprotected_ranges"]:
                        entry["unprotected_ranges"] = [_ranges(r, sheet_names) for r in item["unprotected_ranges"]]
                    if item.get("description"):
                        entry["description"] = "〈伏せ字〉"
                    safe_prot.append(entry)
                if safe_prot:
                    safe["protected_ranges"] = safe_prot
            if isinstance(sheet.get("basic_filter"), dict):
                bf = _safe_filter_obj(sheet["basic_filter"], sheet_names, is_view=False)
                if bf:
                    safe["basic_filter"] = bf
            if isinstance(sheet.get("filter_views"), list) and sheet["filter_views"]:
                fvs = [
                    _safe_filter_obj(fv, sheet_names, is_view=True)
                    for fv in sheet["filter_views"]
                    if isinstance(fv, dict)
                ]
                if fvs:
                    safe["filter_views"] = fvs
            if isinstance(sheet.get("tables"), list) and sheet["tables"]:
                safe_tables = []
                for tbl in sheet["tables"]:
                    if not isinstance(tbl, dict):
                        continue
                    entry = {}
                    if "table_id" in tbl:
                        entry["table_id"] = tbl["table_id"]
                    if isinstance(tbl.get("name"), str) and tbl["name"]:
                        entry["name"] = aliases("table", formula.normalized_name(tbl["name"]))
                    if "range" in tbl:
                        entry["range"] = _ranges(tbl["range"], sheet_names)
                    if isinstance(tbl.get("rows_properties"), dict) and tbl["rows_properties"]:
                        entry["rows_properties"] = {
                            k: tbl["rows_properties"][k]
                            for k in (
                                "headerColorStyle",
                                "firstBandColorStyle",
                                "secondBandColorStyle",
                                "footerColorStyle",
                            )
                            if k in tbl["rows_properties"]
                        }
                    if isinstance(tbl.get("column_properties"), list) and tbl["column_properties"]:
                        cols = []
                        for col in tbl["column_properties"]:
                            if not isinstance(col, dict):
                                continue
                            c_entry = {k: col[k] for k in ("column_index", "column_type") if k in col}
                            if isinstance(col.get("column_name"), str) and col["column_name"]:
                                # Same alias the structured formulas use for
                                # this column, so the two can be correlated
                                # without disclosing the authored name.
                                c_entry["column_name"] = aliases("column", formula.normalized_name(col["column_name"]))
                            if c_entry:
                                cols.append(c_entry)
                        if cols:
                            entry["column_properties"] = cols
                    safe_tables.append(entry)
                if safe_tables:
                    safe["tables"] = safe_tables
            if isinstance(sheet.get("charts"), list) and sheet["charts"]:
                charts = _safe_charts(sheet["charts"], sheet_names)
                if charts:
                    safe["charts"] = charts
            if isinstance(sheet.get("banded_ranges"), list) and sheet["banded_ranges"]:
                banded = _safe_banded_ranges(sheet["banded_ranges"], sheet_names)
                if banded:
                    safe["banded_ranges"] = banded
            for key in ("row_groups", "column_groups"):
                if isinstance(sheet.get(key), list) and sheet[key]:
                    safe[key] = [
                        {k: g[k] for k in ("start_index", "end_index", "depth", "collapsed") if k in g}
                        for g in sheet[key]
                        if isinstance(g, dict)
                    ]
            for key in ("row_metadata", "column_metadata"):
                if isinstance(sheet.get(key), dict):
                    meta = _safe_dim_metadata(sheet[key])
                    if meta:
                        safe[key] = meta
            if isinstance(sheet.get("setting_dependencies"), list):
                safe["setting_dependencies"] = _safe_setting_dependencies(sheet["setting_dependencies"], sheet_names)
            safe_sheets.append(safe)
        out["sheets"] = safe_sheets
        spreadsheets.append(out)
    safe_result["spreadsheets"] = spreadsheets
    if result.get("unfollowed_import_ids"):
        safe_result["unfollowed_import_ids"] = result["unfollowed_import_ids"]
    if isinstance(result.get("failed_imports"), list):
        safe_failed = [
            {"spreadsheet_id": item["spreadsheet_id"], "error": "unavailable"}
            for item in result["failed_imports"]
            if isinstance(item, dict)
            and isinstance(item.get("spreadsheet_id"), str)
            and is_book_pseudonym(item["spreadsheet_id"])
        ]
        if safe_failed:
            safe_result["failed_imports"] = safe_failed
    if isinstance(result.get("reviewed_cells"), list):
        safe_result["reviewed_cells"] = result["reviewed_cells"]
    if isinstance(result.get("reviewed_cells_meta"), dict):
        safe_result["reviewed_cells_meta"] = {
            k: result["reviewed_cells_meta"][k]
            for k in ("format_version", "historical", "observed_period", "pseudonymized")
            if k in result["reviewed_cells_meta"]
        }
    return safe_result
