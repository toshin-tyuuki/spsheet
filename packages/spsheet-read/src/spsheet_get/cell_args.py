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
    parser.add_argument("--suggest", action="append", default=[], metavar="RANGE", required=bool(kind),
                        help=f"確認を提案する範囲　例 \"'Sheet1'!A1:D1\" （各200セル以下，最大{MAX_SUGGESTIONS}件）")
    parser.add_argument("--purpose", default="", help="調査の目的（100文字まで）")
    parser.add_argument("--range-note", nargs=2, action="append", default=[], metavar=("RANGE", "TEXT"),
                        help="提案した範囲ごとの用途（200文字まで）")
    parser.add_argument("--mask-group", nargs=2, action="append", default=[], metavar=("NAME", "RANGE"),
                        help="同じ仮名を使うグループ名と提案内の範囲（複数可）")
    parser.add_argument("--reason", default="", help=f"範囲を確認する理由（{MAX_REASON}文字まで）")
    parser.add_argument("--save-as", metavar="PATH",
                        help="保存するファイル名の候補．request header では指定しない")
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
        return "\n".join(lines)


def group_name(text: str) -> str:
    name = " ".join(text.split())
    if not 1 <= len(name) <= 40:
        raise ValueError("グループ名は1〜40文字で入力してください")
    return name


def suggestion_from_args(parser: argparse.ArgumentParser, args: argparse.Namespace, *, share=False) -> Suggestion:
    spreadsheet_id = None
    if args.spreadsheet_id is not None:
        spreadsheet_id = extract_spreadsheet_id(args.spreadsheet_id)
        if spreadsheet_id is None:
            parser.error("--id: IDまたはURLの形式が正しくありません")
    if len(args.suggest) > MAX_SUGGESTIONS:
        parser.error(f"--suggest は{MAX_SUGGESTIONS}個までです")
    ranges = []
    for text in args.suggest:
        try:
            ranges.append(parse_range(text))
        except ValueError as exc:
            parser.error(f"--suggest {text!r}: {exc}")
    reason = re.sub(r"\s+", " ", args.reason).strip()
    if len(reason) > MAX_REASON:
        parser.error(f"--reason は{MAX_REASON}文字までです")
    if args.save_as and not args.project and not SAFE_SAVE_AS.fullmatch(args.save_as):
        parser.error("--save-as: 使える文字は，文字・数字・空白と . - _ / \\ : ~ です")
    purpose = " ".join(args.purpose.split())
    if len(purpose) > 100:
        parser.error("--purpose は100文字までです")
    notes, groups = {}, []
    assigned = {}
    try:
        for text, note in args.range_note:
            area = parse_range(text)
            note = " ".join(note.split())
            if area not in ranges or area in notes or not 1 <= len(note) <= 200:
                parser.error("--range-note は --suggest と同じ範囲に1件，1〜200文字で指定してください")
            notes[area] = note
        for name, text in args.mask_group:
            area, name = parse_range(text), group_name(name)
            if not any(r.contains((area.sheet, area.first_row, area.first_col))
                       and r.contains((area.sheet, area.last_row, area.last_col)) for r in ranges):
                parser.error("--mask-group は --suggest の範囲内で指定してください")
            for row in range(area.first_row, area.last_row + 1):
                for col in range(area.first_col, area.last_col + 1):
                    key = (area.sheet, row, col)
                    if assigned.setdefault(key, name) != name:
                        parser.error("同じセルに異なる仮名グループは指定できません")
            if (area, name) not in groups:
                groups.append((area, name))
    except ValueError as exc:
        parser.error(str(exc))
    if args.project and args.save_as:
        try:
            args.save_as = (cell_exports.shared_path(args.project, args.save_as) if share
                            else projects.json_path(args.project, "reviewed", args.save_as))
        except (OSError, ValueError) as exc:
            parser.error(str(exc))
    return Suggestion(spreadsheet_id, tuple(ranges), reason, Path(args.save_as) if args.save_as else None,
                      purpose, tuple(notes.items()), tuple(groups), args.project)
