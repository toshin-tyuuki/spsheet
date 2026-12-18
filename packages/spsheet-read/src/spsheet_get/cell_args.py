"""Tk-independent arguments for cell requests and direct review."""
import argparse
from dataclasses import dataclass, field
from pathlib import Path
import re

from spsheet_core import extract_id, projects
from . import cell_exports
from .cell_selection import CellRange, parse_range

MAX_REASON = 600


def build_parser(prog=None, *, kind=None) -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog=prog,
        description="見出しの共有を依頼します．各範囲は1行に限ります．" if kind == "header" else
                    "共有するセルの選択を人に依頼します．" if kind else
                    "共有するセルを画面で選んで保存します．IDを指定すると起動時にシートを読み込みます．",
    )
    projects.add_project_option(parser, required=bool(kind))
    parser.add_argument("--id", dest="spreadsheet_id", metavar="ID_OR_URL", required=bool(kind),
                        help="スプレッドシートのIDまたはURL")
    parser.add_argument("--suggest", action="append", default=[], metavar="RANGE", required=False,
                        help=f"確認を提案する範囲　例 \"'Sheet1'!A1:D1\" または \"sheet_id:0!A1:D1\"（各200セル以下，最大{MAX_SUGGESTIONS}件）")
    parser.add_argument("--purpose", default="", help="調査の目的（100文字まで）")
    parser.add_argument("--range-note", nargs=2, action="append", default=[], metavar=("RANGE", "TEXT"),
                        help="提案した範囲ごとの用途（200文字まで）")
    parser.add_argument("--mask-group", nargs=2, action="append", default=[], metavar=("NAME", "RANGE"),
                        help="同じ仮名を使うグループ名と提案内の範囲（複数可）")
    parser.add_argument("--mask-if", nargs=4, action="append", default=[],
                        metavar=("NAME", "RANGE", "MODE", "QUERY"),
                        help="提案内の一致セルを仮名化（部分一致・完全一致・正規表現）")
    parser.add_argument("--reason", default="", help=f"範囲を確認する理由（{MAX_REASON}文字まで）")
    parser.add_argument("--save-as", metavar="PATH",
                        help="見出しのファイル名は自動で決まるため通常は指定しない（header-日時-乱数.json の形だけ受け付ける）"
                        if kind == "header" else "保存するファイル名の候補")
    if kind in ("cells", "header"):
        parser.add_argument("--verify", metavar="FILE",
                            help="共有済みのセルファイルを公開証跡と独立照合する（Googleへ接続しない）")
    return parser


def extract_spreadsheet_id(text: str) -> str | None:
    """Accept a bare spreadsheet ID or a spreadsheet URL."""
    return extract_id(text.strip())


MAX_SUGGESTIONS = 12
SAFE_SAVE_AS = re.compile(r"[\w .\-/\\:~]+")


@dataclass(frozen=True)
class Suggestion:
    """What the AI proposes on the command line. It only pre-fills the screen: the person selects and confirms."""

    spreadsheet_id: str | None = None
    ranges: tuple[CellRange, ...] = ()
    reason: str = ""
    save_as: Path | None = None
    purpose: str = ""
    notes: tuple[tuple[CellRange, str], ...] = ()
    groups: tuple[tuple[CellRange, str], ...] = ()
    project: Path | None = field(default=None, compare=False)
    verify: str | None = None
    mask_rules: tuple[tuple[CellRange, str, str, str], ...] = ()

    def description(self) -> str:
        lines = []
        if self.purpose:
            lines.append(f"目的　{self.purpose}")
        if self.reason:
            lines.append(f"理由　{self.reason}")
        for area, note in self.notes:
            lines.append(f"{area.a1}　{note}")
        for group in dict.fromkeys(name for _, name in self.groups):
            areas = " ↔ ".join(area.a1 for area, name in self.groups if name == group)
            lines.append(f"仮名化の提案　{group}　{areas}")
        for area, group, mode, query in self.mask_rules:
            lines.append(f"仮名化の提案　{group}　{area.a1}　{mode}「{query}」")
        return "\n".join(lines)


def group_name(text: str) -> str:
    name = " ".join(text.split())
    if not 1 <= len(name) <= 40:
        raise ValueError("グループ名は1〜40文字で入力してください")
    return name


class SuggestionError(ValueError):
    """A local validation message containing no supplied text."""


def suggestion_from_args(parser: argparse.ArgumentParser, args: argparse.Namespace, *, share=False) -> Suggestion:
    def fail(message):
        if share:
            raise SuggestionError(message)
        parser.error(message)

    spreadsheet_id = None
    if args.spreadsheet_id is not None:
        spreadsheet_id = extract_spreadsheet_id(args.spreadsheet_id)
        if spreadsheet_id is None:
            fail("--id: IDまたはURLの形式が正しくありません")
    if args.save_as == "":
        fail("--save-as に保存先を指定してください")
    verify = getattr(args, "verify", None)
    if verify is not None:
        if any((args.suggest, args.range_note, args.mask_group, args.mask_if, args.save_as,
                args.purpose.strip(), args.reason.strip())):
            fail("--verify では --project，--id，--verify だけを指定してください")
        if args.project and share:
            try:
                verify = cell_exports.shared_path(args.project, verify).name
            except ValueError:
                fail("--verify は案件の共有JSONファイル名を指定してください")
        return Suggestion(spreadsheet_id, (), "", None, "", (), (), args.project, verify=verify)
    if len(args.suggest) > MAX_SUGGESTIONS:
        fail(f"--suggest は{MAX_SUGGESTIONS}個までです")
    ranges = []
    for text in args.suggest:
        try:
            ranges.append(parse_range(text))
        except ValueError:
            fail(f"--suggest {len(ranges)+1}件目はシート指定と矩形A1範囲（200セル以下）を確認してください")
    reason = re.sub(r"\s+", " ", args.reason).strip()
    if len(reason) > MAX_REASON:
        fail(f"--reason は{MAX_REASON}文字までです")
    if args.save_as and not args.project and not SAFE_SAVE_AS.fullmatch(args.save_as):
        fail("--save-as: 使える文字は，文字・数字・空白と . - _ / \\ : ~ です")
    purpose = " ".join(args.purpose.split())
    if len(purpose) > 100:
        fail("--purpose は100文字までです")
    notes, groups = {}, []
    assigned = {}
    try:
        for text, note in args.range_note:
            area = parse_range(text)
            note = " ".join(note.split())
            if area not in ranges or area in notes or not 1 <= len(note) <= 200:
                fail("--range-note は --suggest と同じ範囲に1件，1〜200文字で指定してください")
            notes[area] = note
        rules = []
        if len(args.mask_if) > MAX_SUGGESTIONS:
            fail("条件付き仮名化は12件までです")
        for name, text, *condition in args.mask_group + args.mask_if:
            area, name = parse_range(text), group_name(name)
            if not any(r.encloses(area) for r in ranges):
                fail(("--mask-if" if condition else "--mask-group") + " は --suggest の範囲内で指定してください")
            target_sheet = ("id", area.sheet_id) if area.sheet_id is not None else ("name", area.sheet)
            for row in range(area.first_row, area.last_row + 1):
                for col in range(area.first_col, area.last_col + 1):
                    key = (target_sheet, row, col)
                    if assigned.setdefault(key, name) != name:
                        fail("同じセルに異なる仮名グループは指定できません")
            if condition:
                mode, query = condition
                if (mode not in ("部分一致", "完全一致", "正規表現")
                        or not 1 <= len(query) <= 200 or not query.isprintable()):
                    fail("--mask-if は部分一致・完全一致・正規表現と1〜200文字の検索語を指定してください")
                if mode == "正規表現":
                    try:
                        re.compile(query)
                    except (re.error, RecursionError, OverflowError):
                        fail("--mask-if の正規表現を確認してください")
                rules.append((area, name, mode, query))
            elif (area, name) not in groups:
                groups.append((area, name))
    except SuggestionError:
        raise
    except ValueError:
        fail("--range-note・--mask-group・--mask-if の範囲とグループ名を確認してください")
    if args.project and args.save_as:
        try:
            args.save_as = (cell_exports.shared_path(args.project, args.save_as) if share
                            else projects.json_path(args.project, "reviewed", args.save_as))
        except ValueError:
            fail("--save-as は案件内のJSONファイル名を指定してください")
    return Suggestion(spreadsheet_id, tuple(ranges), reason, Path(args.save_as) if args.save_as else None,
                      purpose, tuple(notes.items()), tuple(groups), args.project, mask_rules=tuple(rules))
