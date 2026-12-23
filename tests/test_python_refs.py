import unittest

from spsheet_get.python_refs import analyze


def by_method(refs, method):
    return [ref for ref in refs if ref["method"] == method]


class PythonReferenceTests(unittest.TestCase):
    def test_finds_gspread_and_google_api_calls(self):
        source = """
BOOK = "syntheticbook1234567890"
gc.open_by_key(BOOK).worksheet("Roster").get("A1:B4")
service.spreadsheets().values().update(
    spreadsheetId=BOOK, range="Roster!A1", body={})
"""
        refs = analyze(source)
        opened = by_method(refs, "open_by_key")
        selected = by_method(refs, "worksheet")
        read = by_method(refs, "get")
        written = by_method(refs, "update")
        self.assertEqual([(r["book"], r["operation"]) for r in opened], [("syntheticbook1234567890", "open")])
        self.assertEqual(opened[0]["line"], 3)
        self.assertEqual(
            [(r["book"], r["tab"], r["operation"]) for r in selected],
            [("syntheticbook1234567890", "Roster", "reference")],
        )
        self.assertEqual(
            [(r["book"], r["tab"], r["range"], r["operation"]) for r in read],
            [("syntheticbook1234567890", "Roster", "A1:B4", "read")],
        )
        self.assertEqual(
            [(r["book"], r["range"], r["operation"]) for r in written],
            [("syntheticbook1234567890", "Roster!A1", "write")],
        )
        self.assertTrue(all(ref["resolved"] for ref in refs))

    def test_keeps_dynamic_ids_as_unresolved(self):
        refs = analyze('gc.open_by_key(config["book"])')
        self.assertEqual(len(refs), 1)
        self.assertEqual(refs[0]["book"], None)
        self.assertEqual(refs[0]["operation"], "open")
        self.assertFalse(refs[0]["resolved"])

    def test_ignores_unrelated_get_calls(self):
        self.assertEqual(analyze('response.get("name")'), [])
        self.assertEqual(analyze('unknown.get("A1")'), [])

    def test_builtin_range_and_bare_sheet_calls_are_not_sheets(self):
        source = """
for i in range(10):
    pass
get_values("A1")
get_all_values()
batch_get(["A1"])
update_cell(1, 2, "v")
thing.range("A1")
"""
        self.assertEqual(analyze(source), [])

    def test_worksheet_range_is_kept(self):
        source = """
wb = gc.open_by_key("syntheticbook1234567890")
ws = wb.worksheet("Roster")
ws.range("A1:B2")
wb.worksheet("Roster").range("C1")
"""
        refs = by_method(analyze(source), "range")
        self.assertEqual(
            [(r["book"], r["tab"], r["range"], r["operation"], r["resolved"]) for r in refs],
            [
                ("syntheticbook1234567890", "Roster", "A1:B2", "read", True),
                ("syntheticbook1234567890", "Roster", "C1", "read", True),
            ],
        )

    def test_add_and_insert_sheet_create_but_selection_references(self):
        source = """
wb = gc.open_by_key("syntheticbook1234567890")
wb.add_worksheet("NewTab")
wb.insert_sheet("Inserted", 1)
wb.get_worksheet(0)
wb.worksheet("Roster")
"""
        refs = analyze(source)
        self.assertEqual(
            [(r["method"], r["tab"], r["operation"]) for r in by_method(refs, "add_worksheet")],
            [("add_worksheet", "NewTab", "create")],
        )
        self.assertEqual(
            [(r["method"], r["tab"], r["operation"]) for r in by_method(refs, "insert_sheet")],
            [("insert_sheet", "Inserted", "create")],
        )
        self.assertEqual(
            [(r["method"], r["tab"], r["operation"]) for r in by_method(refs, "get_worksheet")],
            [("get_worksheet", None, "reference")],
        )
        self.assertEqual(
            [(r["method"], r["tab"], r["operation"]) for r in by_method(refs, "worksheet")],
            [("worksheet", "Roster", "reference")],
        )

    def test_resolves_dict_config_and_string_building(self):
        source = """
CONFIG = {"book": "synthetic-book"}
PREFIX = "synthetic-"
gc.open_by_key(CONFIG["book"])
gc.open_by_key(CONFIG.get("book"))
gc.open_by_key(f"{PREFIX}book")
gc.open_by_key(PREFIX + "book")
gc.open_by_key("synthetic-%s" % "book")
"""
        refs = by_method(analyze(source), "open_by_key")
        self.assertEqual([ref["book"] for ref in refs], ["synthetic-book"] * 4 + [None])

    def test_percent_and_format_building_stays_unresolved(self):
        # Evaluating these could allocate based on a huge width in the
        # analyzed source, so they must never be evaluated at all.
        source = (
            'gc.open_by_key("%999999999s" % "x")\n'
            'gc.open_by_key("{:999999999}".format("x"))\n'
            'gc.open_by_key("{}".format("synthetic-book"))'
        )
        refs = by_method(analyze(source), "open_by_key")
        self.assertEqual([ref["book"] for ref in refs], [None, None, None])

    def test_conflicting_and_dynamic_assignments_stay_unresolved(self):
        conflicting = analyze('BOOK = "a-book"\nBOOK = "b-book"\ngc.open_by_key(BOOK)')
        reassigned = analyze('BOOK = "a-book"\nBOOK = input()\ngc.open_by_key(BOOK)')
        for refs in (conflicting, reassigned):
            opened = by_method(refs, "open_by_key")
            self.assertEqual([ref["book"] for ref in opened], [None])

    def test_augmented_assignment_never_reuses_a_later_value_for_earlier_calls(self):
        source = "BOOK = 'syntheticbook1234567890'\ngc.open_by_key(BOOK)\nBOOK += '-later'\ngc.open_by_key(BOOK)\n"
        opened = by_method(analyze(source), "open_by_key")
        self.assertEqual([ref["book"] for ref in opened], [None, None])

    def test_mutated_dicts_do_not_resolve_old_book_values(self):
        mutations = (
            "CONFIG.clear()",
            "CONFIG.pop('book')",
            "CONFIG.popitem()",
            "CONFIG.setdefault('book', 'syntheticbook1234567891')",
            "CONFIG['book'] += '-later'",
            "del CONFIG['book']",
            "alias = CONFIG\nother = alias\nother['book'] = 'syntheticbook1234567891'",
        )
        for mutation in mutations:
            with self.subTest(mutation=mutation):
                source = (
                    "CONFIG = {'book': 'syntheticbook1234567890'}\n"
                    f"{mutation}\n"
                    "gc.open_by_key(CONFIG.get('book', 'syntheticbook1234567891'))\n"
                )
                opened = by_method(analyze(source), "open_by_key")
                self.assertEqual([ref["book"] for ref in opened], [None])

    def test_credential_named_values_are_never_resolved(self):
        refs = analyze('TOKEN = "synthetic-secret-value"\ngc.open_by_key(TOKEN)')
        opened = by_method(refs, "open_by_key")
        self.assertEqual([ref["book"] for ref in opened], [None])
        self.assertNotIn("synthetic-secret-value", str(refs))

    def test_tracks_worksheet_variables(self):
        source = """
wb = gc.open_by_key("synthetic-book")
ws = wb.worksheet("Roster")
ws.append(["x"], "Roster!A1")
ws.get("A1:B2")
other.get("name")
"""
        refs = analyze(source)
        appended = by_method(refs, "append")
        read = by_method(refs, "get")
        self.assertEqual(
            [(r["book"], r["tab"], r["range"], r["operation"]) for r in appended],
            [("synthetic-book", "Roster", "Roster!A1", "write")],
        )
        self.assertEqual([(r["book"], r["tab"], r["range"]) for r in read], [("synthetic-book", "Roster", "A1:B2")])

    def test_open_by_url_and_api_positional_arguments(self):
        source = """
gc.open_by_url("https://docs.google.com/spreadsheets/d/synthetic-book/edit")
service.spreadsheets().values().batchGet("synthetic-book", ["Roster!A1", "Roster!B1"])
service.spreadsheets().get(spreadsheetId="synthetic-book")
"""
        refs = analyze(source)
        opened = by_method(refs, "open_by_url")
        batched = by_method(refs, "batchGet")
        metadata = [ref for ref in by_method(refs, "get") if ref["range"] is None]
        self.assertEqual([r["book"] for r in opened], ["synthetic-book"])
        self.assertEqual(
            [(r["book"], r["tab"], r["range"], r["operation"]) for r in batched],
            [("synthetic-book", "Roster", "Roster!A1", "read"), ("synthetic-book", "Roster", "Roster!B1", "read")],
        )
        self.assertEqual([(r["book"], r["operation"]) for r in metadata], [("synthetic-book", "read")])

    def test_worksheet_by_index_keeps_book_without_tab_name(self):
        refs = analyze('gc.open_by_key("synthetic-book").get_worksheet(0).get_all_values()')
        read = by_method(refs, "get_all_values")
        self.assertEqual([(r["book"], r["tab"], r["operation"]) for r in read], [("synthetic-book", None, "read")])

    def test_open_and_create_require_a_gspread_client(self):
        source = """
path.open('r')
db.create('table')
open('file.txt')
gc = gspread.service_account(filename='creds.json')
gc.open('台帳')
client = gspread.authorize(creds)
client.create('新規')
gspread.oauth().open('台帳2')
"""
        refs = analyze(source)
        self.assertEqual([r["book_title"] for r in by_method(refs, "open")], ["台帳", "台帳2"])
        self.assertEqual([r["book_title"] for r in by_method(refs, "create")], ["新規"])

    def test_dynamic_worksheet_tab_is_unresolved(self):
        refs = analyze("gc.open_by_key('syntheticbook1234567890').worksheet(tab).get('A1')")
        selected = by_method(refs, "worksheet")
        read = by_method(refs, "get")
        self.assertEqual(
            [(r["book"], r["tab"], r["resolved"]) for r in selected], [("syntheticbook1234567890", None, False)]
        )
        self.assertEqual(
            [(r["book"], r["tab"], r["range"], r["resolved"]) for r in read],
            [("syntheticbook1234567890", None, "A1", False)],
        )
        qualified = analyze("gc.open_by_key('syntheticbook1234567890').worksheet(tab).get(\"'シート甲'!A1\")")
        read = by_method(qualified, "get")
        self.assertEqual([(r["tab"], r["resolved"]) for r in read], [("シート甲", True)])

    def test_parameter_and_loop_target_shadow_outer_constant(self):
        source = "BOOK = 'syntheticbook1234567890'\ndef f(BOOK):\n    return gc.open_by_key(BOOK)\n"
        refs = by_method(analyze(source), "open_by_key")
        self.assertEqual([ref["book"] for ref in refs], [None])
        loop = "BOOK = 'syntheticbook1234567890'\nfor BOOK in books:\n    gc.open_by_key(BOOK)\n"
        refs = by_method(analyze(loop), "open_by_key")
        self.assertEqual([ref["book"] for ref in refs], [None])

    def test_range_is_not_mistaken_for_a_book_id(self):
        source = "spreadsheet = gc.open_by_key('syntheticbook1234567890')\nspreadsheet.worksheet('Roster').get('A1:B4')"
        read = by_method(analyze(source), "get")
        self.assertEqual(
            [(r["book"], r["tab"], r["range"]) for r in read], [("syntheticbook1234567890", "Roster", "A1:B4")]
        )

    def test_numeric_arguments_are_not_ranges(self):
        source = "ws.update_cell(1, 2, 'v')\nws.insert_row(['a'], 2)\nws.delete_row(3)\n"
        refs = analyze(source)
        self.assertEqual([r["range"] for r in refs], [None, None, None])

    def test_api_range_supplies_the_tab(self):
        source = (
            "service.spreadsheets().values().get("
            "spreadsheetId='syntheticbook1234567890', range='Missing!A1')\n"
            "service.spreadsheets().values().batchGet("
            "'syntheticbook1234567890', ['Roster!A1', 'Roster!B1'])\n"
        )
        refs = analyze(source)
        self.assertEqual(
            [(r["tab"], r["range"], r["resolved"]) for r in refs],
            [("Missing", "Missing!A1", True), ("Roster", "Roster!A1", True), ("Roster", "Roster!B1", True)],
        )

    def test_a_tab_inside_the_range_wins_over_the_receiver(self):
        refs = analyze(
            "ws = gc.open_by_key('syntheticbook1234567890').worksheet('Roster')\n"
            "ws.get_values(\"'Missing'!A1:B2\")\n"
            "ws.get_values('A1:B2')\n"
        )
        self.assertEqual([r["tab"] for r in by_method(refs, "get_values")], ["Missing", "Roster"])

    def test_api_batch_ranges_are_split_per_reference(self):
        source = (
            "service.spreadsheets().values().batchGet("
            "spreadsheetId='syntheticbook1234567890', "
            "ranges=['Roster!A1', 'Missing!A2'])\n"
        )
        batched = by_method(analyze(source), "batchGet")
        self.assertEqual(
            [(r["book"], r["tab"], r["range"], r["resolved"]) for r in batched],
            [
                ("syntheticbook1234567890", "Roster", "Roster!A1", True),
                ("syntheticbook1234567890", "Missing", "Missing!A2", True),
            ],
        )

    def test_batch_ranges_keep_commas_inside_quoted_tab_names(self):
        listed = (
            "service.spreadsheets().values().batchGet("
            "'syntheticbook1234567890', [\"'My,Sheet'!A1\", \"'Other,Tab'!B2\"])\n"
        )
        batched = by_method(analyze(listed), "batchGet")
        self.assertEqual(
            [(r["tab"], r["range"]) for r in batched], [("My,Sheet", "'My,Sheet'!A1"), ("Other,Tab", "'Other,Tab'!B2")]
        )
        joined = (
            "service.spreadsheets().values().batchGet("
            "spreadsheetId='syntheticbook1234567890', "
            "ranges=\"'My,Sheet'!A1,'Other,Tab'!B2\")\n"
        )
        batched = by_method(analyze(joined), "batchGet")
        self.assertEqual(
            [(r["tab"], r["range"]) for r in batched], [("My,Sheet", "'My,Sheet'!A1"), ("Other,Tab", "'Other,Tab'!B2")]
        )

    def test_batch_dynamic_elements_stay_unresolved(self):
        source = (
            "service.spreadsheets().values().batchGet("
            "spreadsheetId='syntheticbook1234567890', "
            "ranges=['Roster!A1', tab_name, f'{tab_name}!A2', 'Missing!A2'])\n"
            "service.spreadsheets().values().batchGet("
            "spreadsheetId='syntheticbook1234567890', ranges=ranges_var)\n"
            "service.spreadsheets().values().batchGet("
            "spreadsheetId='syntheticbook1234567890', ranges=['Roster!A1', *rest])\n"
        )
        batched = by_method(analyze(source), "batchGet")
        self.assertEqual(
            [(r["tab"], r["range"], r["resolved"]) for r in batched],
            [
                ("Roster", "Roster!A1", True),
                (None, None, False),
                (None, None, False),
                ("Missing", "Missing!A2", True),
                (None, None, False),
                ("Roster", "Roster!A1", True),
                (None, None, False),
            ],
        )

    def test_batch_clear_ranges_are_writes(self):
        source = (
            "v = service.spreadsheets().values()\n"
            "v.batchClear(spreadsheetId='syntheticbook1234567890', body={'ranges': ['Roster!A1', 'Log!B2']})\n"
            "v.batchClear(spreadsheetId='syntheticbook1234567890', body=payload)\n"
            "gc.open_by_key('syntheticbook1234567890').worksheet('Roster').batch_clear(['A1', 'B1:C2'])\n"
        )
        rows = analyze(source)
        self.assertEqual(
            [(r["tab"], r["range"], r["operation"], r["resolved"]) for r in by_method(rows, "batchClear")],
            [
                ("Roster", "Roster!A1", "write", True),
                ("Log", "Log!B2", "write", True),
                (None, None, "write", False),
            ],
        )
        self.assertEqual(
            [(r["tab"], r["range"], r["operation"]) for r in by_method(rows, "batch_clear")],
            [("Roster", "A1", "write"), ("Roster", "B1:C2", "write")],
        )

    def test_gspread_batch_get_is_split_per_range(self):
        source = "gc.open_by_key('syntheticbook1234567890').worksheet('Roster').batch_get(['A1', 'B1:C2'])\n"
        batched = by_method(analyze(source), "batch_get")
        self.assertEqual(
            [(r["tab"], r["range"], r["resolved"]) for r in batched],
            [("Roster", "A1", True), ("Roster", "B1:C2", True)],
        )

    def test_short_book_id_is_not_resolved(self):
        short = by_method(analyze("gc.open_by_key('abc')"), "open_by_key")
        self.assertEqual([(r["book"], r["resolved"]) for r in short], [("abc", False)])
        full = by_method(analyze("gc.open_by_key('syntheticbook1234567890')"), "open_by_key")
        self.assertEqual([(r["book"], r["resolved"]) for r in full], [("syntheticbook1234567890", True)])

    def test_environment_names_are_kept_without_values(self):
        source = (
            "import os\n"
            "bid = os.getenv('BOOK_ID')\n"
            "gc.open_by_key(os.getenv('BOOK_ID'))\n"
            "gc.open_by_key(os.environ['BOOK_ID2'])\n"
            "gc.open_by_key(os.environ.get('BOOK_ID3'))\n"
            "gc.open_by_key(bid)\n"
            "gc.open_by_key(os.environ['BOOK_ID4']).worksheet('Roster').get('A1')\n"
            "gc.open_by_key('syntheticbook1234567890')\n"
        )
        refs = by_method(analyze(source), "open_by_key")
        self.assertEqual(
            [r["env_names"] for r in refs], [["BOOK_ID"], ["BOOK_ID2"], ["BOOK_ID3"], ["BOOK_ID"], ["BOOK_ID4"], []]
        )
        self.assertEqual([r["book"] for r in refs], [None] * 5 + ["syntheticbook1234567890"])
        read = by_method(analyze(source), "get")
        self.assertEqual([r["env_names"] for r in read], [["BOOK_ID4"]])
        aliased = by_method(analyze("import os as o\ngc.open_by_key(o.getenv('BOOK_ID9'))"), "open_by_key")
        self.assertEqual([r["env_names"] for r in aliased], [["BOOK_ID9"]])

    def test_secret_dict_keys_do_not_resolve_but_other_keys_do(self):
        source = (
            "CONFIG = {'api_key': 'synthetic-secret', 'book': 'syntheticbook1234567890'}\n"
            "gc.open_by_key(CONFIG['api_key'])\n"
            "gc.open_by_key(CONFIG.get('token', 'syntheticbook1234567891'))\n"
            "gc.open_by_key(CONFIG['book'])\n"
        )
        refs = analyze(source)
        opened = by_method(refs, "open_by_key")
        self.assertEqual([r["book"] for r in opened], [None, None, "syntheticbook1234567890"])
        self.assertNotIn("synthetic-secret", str(refs))

    def test_reassignment_drops_stale_bindings_clients_and_dicts(self):
        stale_ws = (
            "wb = gc.open_by_key('syntheticbook1234567890')\n"
            "ws = wb.worksheet('Roster')\n"
            "ws = other()\n"
            "ws.get_all_values()\n"
        )
        read = by_method(analyze(stale_ws), "get_all_values")
        self.assertEqual([(r["book"], r["tab"]) for r in read], [(None, None)])
        alias_ws = stale_ws.replace("ws.get_all_values()", "ws2 = ws\nws2.get_all_values()")
        read = by_method(analyze(alias_ws), "get_all_values")
        self.assertEqual([(r["book"], r["tab"]) for r in read], [(None, None)])
        stale_gc = "import gspread\ngc = gspread.authorize(creds)\ngc = make_client()\ngc.open('Title')\n"
        self.assertEqual(by_method(analyze(stale_gc), "open"), [])
        alias_gc = stale_gc.replace("gc.open('Title')", "other = gc\nother.open('Title')")
        self.assertEqual(by_method(analyze(alias_gc), "open"), [])
        mutated = (
            "CONFIG = {'book': 'syntheticbook1234567890'}\n"
            "CONFIG.update({'book': 'syntheticbook1234567891'})\n"
            "gc.open_by_key(CONFIG['book'])\n"
        )
        opened = by_method(analyze(mutated), "open_by_key")
        self.assertEqual([r["book"] for r in opened], [None])
        rebound = (
            "CONFIG = {'book': 'syntheticbook1234567890'}\n"
            "CONFIG = {'book': 'syntheticbook1234567891'}\n"
            "gc.open_by_key(CONFIG['book'])\n"
        )
        opened = by_method(analyze(rebound), "open_by_key")
        self.assertEqual([r["book"] for r in opened], [None])

    def test_except_definition_and_loop_augmentation_shadow_constants(self):
        cases = [
            ("BOOK = 'syntheticbook1234567890'\ntry:\n    pass\nexcept Exception as BOOK:\n    gc.open_by_key(BOOK)"),
            ("BOOK = 'syntheticbook1234567890'\ndef BOOK():\n    pass\ngc.open_by_key(BOOK)"),
            ("BOOK = 'syntheticbook1234567890'\nclass BOOK:\n    pass\ngc.open_by_key(BOOK)"),
            ("BOOK = 'synthetic-'\nfor x in items:\n    BOOK += 'book'\ngc.open_by_key(BOOK)"),
        ]
        for source in cases:
            with self.subTest(source=source.splitlines()[1]):
                opened = by_method(analyze(source), "open_by_key")
                self.assertEqual([r["book"] for r in opened], [None])

    def test_gspread_alias_and_self_client_are_seen(self):
        aliased = "import gspread as gs\ngc = gs.service_account(filename='creds.json')\ngc.open('Title')\n"
        self.assertEqual([r["book_title"] for r in by_method(analyze(aliased), "open")], ["Title"])
        self_client = (
            "import gspread\n"
            "class C:\n"
            "    def __init__(self):\n"
            "        self.gc = gspread.authorize(creds)\n"
            "    def f(self):\n"
            "        self.gc.open('Title2')\n"
        )
        self.assertEqual([r["book_title"] for r in by_method(analyze(self_client), "open")], ["Title2"])
        from_import = "from gspread import authorize\nclient = authorize(creds)\nclient.create('New')\n"
        self.assertEqual([r["book_title"] for r in by_method(analyze(from_import), "create")], ["New"])

    def test_dynamic_api_range_stays_unresolved_despite_option_literals(self):
        book = "syntheticbook1234567890"
        sources = [
            f"service.spreadsheets().values().get(spreadsheetId='{book}', range=dynamic)",
            f"service.spreadsheets().values().get('{book}', dynamic_range)",
            f"service.spreadsheets().values().update('{book}', dynamic_range, 'RAW', [['ABC123']])",
            f"service.spreadsheets().values().update(spreadsheetId='{book}', range=dynamic_range, valueInputOption='RAW', body={{}})",
            f"service.spreadsheets().values().append('{book}', dynamic_range, 'RAW', {{'values': [['x']]}})",
            f"service.spreadsheets().values().batchGet('{book}', dynamic_ranges)",
            f"service.spreadsheets().values().clear('{book}', dynamic_range)",
            f"vals = service.spreadsheets().values()\nvals.get(spreadsheetId='{book}', range=dynamic)",
        ]
        for source in sources:
            with self.subTest(source=source):
                refs = analyze(source)
                self.assertEqual(len(refs), 1, refs)
                self.assertEqual(
                    [(r["range"], r["tab"], r["resolved"], r["created_sheet"]) for r in refs],
                    [(None, None, False, False)],
                )
        env_refs = analyze(
            "import os\nservice.spreadsheets().values().get(spreadsheetId=os.environ['BOOK_ID'], range=dynamic)"
        )
        self.assertEqual([r["env_names"] for r in env_refs], [["BOOK_ID"]])
        self.assertEqual([r["resolved"] for r in env_refs], [False])

    def test_only_the_range_argument_supplies_the_range(self):
        book = "syntheticbook1234567890"
        source = f"""
wb = gc.open_by_key('{book}')
ws = wb.worksheet('Roster')
ws.update('A1', [['RAW']], 'RAW')
ws.append_row(['ABC123'])
ws.append([['x']], 'Roster!A1', value_input_option='RAW')
service.spreadsheets().values().update('{book}', 'Roster!A1', 'RAW', [['x']])
service.spreadsheets().values().get(spreadsheetId='{book}', range="'My,Sheet'!A1")
service.spreadsheets().get(spreadsheetId='{book}')
"""
        refs = analyze(source)
        self.assertEqual(
            [(r["tab"], r["range"], r["resolved"]) for r in by_method(refs, "update")],
            [("Roster", "A1", True), ("Roster", "Roster!A1", True)],
        )
        self.assertEqual(
            [(r["tab"], r["range"], r["resolved"]) for r in by_method(refs, "append_row")], [("Roster", None, True)]
        )
        self.assertEqual(
            [(r["tab"], r["range"], r["resolved"]) for r in by_method(refs, "append")], [("Roster", "Roster!A1", True)]
        )
        self.assertEqual(
            [(r["tab"], r["range"], r["resolved"]) for r in by_method(refs, "get")],
            [("My,Sheet", "'My,Sheet'!A1", True), (None, None, True)],
        )
        self.assertTrue(all(ref["created_sheet"] is False for ref in refs))

    def test_created_sheet_flag_follows_chained_and_aliased_creation(self):
        book = "syntheticbook1234567890"
        source = f"""
wb = gc.open_by_key('{book}')
ws = wb.add_worksheet('NewTab')
ws.update('A1', [['x']])
alias = ws
alias.get('B2')
wb.insert_sheet('Inserted', 1).append_row(['v'])
wb.worksheet('Roster').get('A1')
"""
        refs = analyze(source)
        self.assertEqual(
            [(r["tab"], r["operation"], r["created_sheet"]) for r in by_method(refs, "add_worksheet")],
            [("NewTab", "create", True)],
        )
        self.assertEqual(
            [(r["tab"], r["operation"], r["created_sheet"]) for r in by_method(refs, "insert_sheet")],
            [("Inserted", "create", True)],
        )
        self.assertEqual(
            [(r["tab"], r["range"], r["created_sheet"], r["resolved"]) for r in by_method(refs, "update")],
            [("NewTab", "A1", True, True)],
        )
        self.assertEqual(
            [(r["tab"], r["range"], r["created_sheet"]) for r in by_method(refs, "append_row")],
            [("Inserted", None, True)],
        )
        self.assertEqual(
            [(r["tab"], r["range"], r["created_sheet"]) for r in by_method(refs, "get")],
            [("NewTab", "B2", True), ("Roster", "A1", False)],
        )
        reselected = (
            f"wb = gc.open_by_key('{book}')\n"
            "ws = wb.add_worksheet('NewTab')\n"
            "ws = wb.worksheet('Roster')\n"
            "ws.get_all_values()\n"
        )
        self.assertEqual([r["created_sheet"] for r in by_method(analyze(reselected), "get_all_values")], [False])
        stale = f"wb = gc.open_by_key('{book}')\nws = wb.add_worksheet('NewTab')\nws = other()\nws.get_all_values()\n"
        self.assertEqual(
            [(r["book"], r["created_sheet"]) for r in by_method(analyze(stale), "get_all_values")], [(None, False)]
        )

    def test_append_row_option_position_and_values_first_update(self):
        book = "syntheticbook1234567890"
        source = f"""
wb = gc.open_by_key('{book}')
ws = wb.worksheet('Roster')
ws.append_row(['x'], 'RAW')
ws.append_rows([['x']], 'RAW', 'INSERT_ROWS', 'Roster!A1')
ws.append_row(['x'], table_range='Roster!B1')
ws.update([['x']], 'A1')
ws.update('A2', [['x']])
"""
        refs = analyze(source)
        self.assertEqual(
            [(r["tab"], r["range"], r["resolved"]) for r in by_method(refs, "append_row")],
            [("Roster", None, True), ("Roster", "Roster!B1", True)],
        )
        self.assertEqual(
            [(r["tab"], r["range"], r["resolved"]) for r in by_method(refs, "append_rows")],
            [("Roster", "Roster!A1", True)],
        )
        self.assertEqual(
            [(r["tab"], r["range"], r["resolved"]) for r in by_method(refs, "update")],
            [("Roster", "A1", True), ("Roster", "A2", True)],
        )

    def test_spreadsheets_get_ranges_kwarg_beats_metadata_read(self):
        book = "syntheticbook1234567890"
        source = (
            f"service.spreadsheets().get(spreadsheetId='{book}', ranges=['Roster!A1', dynamic_range])\n"
            f"service.spreadsheets().get(spreadsheetId='{book}')\n"
            f"service.spreadsheets().get('{book}', True, ['Roster!B1'])\n"
        )
        self.assertEqual(
            [(r["tab"], r["range"], r["resolved"]) for r in by_method(analyze(source), "get")],
            [("Roster", "Roster!A1", True), (None, None, False), (None, None, True), ("Roster", "Roster!B1", True)],
        )

    def test_reverse_client_alias_chain_resolves_last_name(self):
        lines = ["import gspread", "gc = gspread.authorize(creds)", "c0 = gc"]
        lines += [f"c{i} = c{i - 1}" for i in range(120, 0, -1)]
        lines.append("c120.open('Title')")
        refs = by_method(analyze("\n".join(lines)), "open")
        self.assertEqual([r["book_title"] for r in refs], ["Title"])

    def test_reverse_worksheet_alias_chain_keeps_book_and_tab(self):
        lines = ["wb = gc.open_by_key('syntheticbook1234567890')", "ws0 = wb.worksheet('Roster')"]
        lines += [f"ws{i} = ws{i - 1}" for i in range(120, 0, -1)]
        lines.append("ws120.get_all_values()")
        lines.append("ws120.get('A1')")
        refs = analyze("\n".join(lines))
        self.assertEqual(
            [(r["book"], r["tab"]) for r in by_method(refs, "get_all_values")], [("syntheticbook1234567890", "Roster")]
        )
        self.assertEqual(
            [(r["book"], r["tab"], r["range"]) for r in by_method(refs, "get")],
            [("syntheticbook1234567890", "Roster", "A1")],
        )

    def test_alias_cycles_stay_unresolved_without_a_base(self):
        clients = by_method(analyze("a = b\nb = a\na.open('T')\nb.open('T2')"), "open")
        self.assertEqual(clients, [])
        sheets = by_method(analyze("sa = sb\nsb = sa\nsa.get_all_values()"), "get_all_values")
        self.assertEqual([(r["book"], r["tab"], r["resolved"]) for r in sheets], [(None, None, False)])

    def test_alias_cycle_with_a_base_resolves_through_the_cycle(self):
        clients = by_method(
            analyze("import gspread\na = b\nb = a\na = gspread.authorize(creds)\na.open('T')\nb.open('T2')\n"), "open"
        )
        self.assertEqual([r["book_title"] for r in clients], ["T", "T2"])
        sheets = by_method(
            analyze(
                "wb = gc.open_by_key('syntheticbook1234567890')\n"
                "sa = sb\n"
                "sb = wb.worksheet('Roster')\n"
                "sa.get_all_values()\n"
            ),
            "get_all_values",
        )
        self.assertEqual([(r["book"], r["tab"]) for r in sheets], [("syntheticbook1234567890", "Roster")])

    def test_intermediate_binding_from_two_step_resolution_is_kept(self):
        # d's two book bindings arrive on either side of a's assignment in
        # successive passes, so a keeps both the intermediate single-book
        # tuple and the final book-less tuple and stays ambiguous, exactly
        # as repeated full passes leave it.
        source = (
            "d = e\n"
            "a = d.worksheet('S')\n"
            "d = f\n"
            "e = gc.open_by_key('syntheticbook1234567890')\n"
            "f = gc.open_by_key('syntheticbook1234567891')\n"
            "a.get_all_values()\n"
            "a.get('A1')\n"
        )
        refs = analyze(source)
        self.assertEqual([(r["book"], r["tab"]) for r in by_method(refs, "get_all_values")], [(None, None)])
        self.assertEqual(by_method(refs, "get"), [])

    def test_conflicting_books_around_worksheet_assignment_stay_ambiguous(self):
        source = (
            "wb = gc.open_by_key('syntheticbook1234567890')\n"
            "ws = wb.worksheet('Roster')\n"
            "wb = gc.open_by_key('syntheticbook1234567891')\n"
            "ws.get_all_values()\n"
        )
        refs = by_method(analyze(source), "get_all_values")
        self.assertEqual([(r["book"], r["tab"]) for r in refs], [(None, None)])

    def test_derived_worksheet_from_reassigned_book_stays_unresolved(self):
        book = "syntheticbook1234567890"
        source = (
            f"Alias = gc.open_by_key('{book}')\n"
            "Alias = make_client()\n"
            "ws = Alias.worksheet('T')\n"
            "ws.get_all_values()\n"
            "ws.get('A1')\n"
            "ws2 = ws\n"
            "ws2.get_all_values()\n"
        )
        refs = analyze(source)
        self.assertEqual(
            [(r["book"], r["tab"], r["resolved"]) for r in by_method(refs, "worksheet")], [(None, "T", False)]
        )
        self.assertEqual(
            [(r["book"], r["tab"], r["resolved"]) for r in by_method(refs, "get_all_values")],
            [(None, None, False), (None, None, False)],
        )
        self.assertEqual(by_method(refs, "get"), [])
        reversed_source = (
            f"ws = Alias.worksheet('T')\nAlias = gc.open_by_key('{book}')\nAlias = make_client()\nws.get_all_values()\n"
        )
        self.assertEqual(
            [(r["book"], r["tab"]) for r in by_method(analyze(reversed_source), "get_all_values")], [(None, None)]
        )
        independent = (
            f"Alias = gc.open_by_key('{book}')\n"
            "Alias = make_client()\n"
            "other = Alias.open_by_key('syntheticbook1234567891')\n"
            "other.worksheet('T').get_all_values()\n"
        )
        self.assertEqual(
            [(r["book"], r["tab"]) for r in by_method(analyze(independent), "get_all_values")],
            [("syntheticbook1234567891", "T")],
        )

    def test_walrus_binding_resolves_like_a_plain_assignment(self):
        book = "syntheticbook1234567890"
        source = f"if (ws:=gc.open_by_key('{book}').worksheet('T')):\n    ws.get_all_values()\n    ws.get('A1')\n"
        refs = analyze(source)
        self.assertEqual(
            [(r["book"], r["tab"], r["resolved"]) for r in by_method(refs, "get_all_values")], [(book, "T", True)]
        )
        self.assertEqual([(r["book"], r["tab"], r["range"]) for r in by_method(refs, "get")], [(book, "T", "A1")])
        literal = by_method(analyze(f"if (BOOK:='{book}'):\n    gc.open_by_key(BOOK)\n"), "open_by_key")
        self.assertEqual([r["book"] for r in literal], [book])
        client = by_method(
            analyze("import gspread\nif (gc:=gspread.authorize(creds)):\n    gc.open('Title')\n"), "open"
        )
        self.assertEqual([r["book_title"] for r in client], ["Title"])

    def test_walrus_reassignment_does_not_settle_stale_or_ambiguous_refs(self):
        book = "syntheticbook1234567890"
        ambiguous = (
            f"wb = gc.open_by_key('{book}')\n"
            "ws = wb.worksheet('Old')\n"
            "if (ws:=wb.worksheet('T')):\n"
            "    ws.get_all_values()\n"
        )
        self.assertEqual(
            [(r["book"], r["tab"]) for r in by_method(analyze(ambiguous), "get_all_values")], [(None, None)]
        )
        replaced = (
            f"wb = gc.open_by_key('{book}')\nws = wb.worksheet('Old')\nif (ws:=other()):\n    ws.get_all_values()\n"
        )
        self.assertEqual(
            [(r["book"], r["tab"]) for r in by_method(analyze(replaced), "get_all_values")], [(None, None)]
        )
        stale_book = (
            f"Alias = gc.open_by_key('{book}')\n"
            "Alias = make_client()\n"
            "if (ws:=Alias.worksheet('T')):\n"
            "    ws.get_all_values()\n"
        )
        self.assertEqual(
            [(r["book"], r["tab"]) for r in by_method(analyze(stale_book), "get_all_values")], [(None, None)]
        )

    def test_walrus_in_unknown_scope_stays_unresolved(self):
        book = "syntheticbook1234567890"
        comprehension = (
            f"wb = gc.open_by_key('{book}')\n"
            "ws = wb.worksheet('Old')\n"
            "vals = [(ws:=wb.worksheet('T')) for _ in items]\n"
            "ws.get_all_values()\n"
        )
        self.assertEqual(
            [(r["book"], r["tab"]) for r in by_method(analyze(comprehension), "get_all_values")], [(None, None)]
        )
        only_in_lambda = f"wb = gc.open_by_key('{book}')\nf = lambda: (ws:=wb.worksheet('T'))\nws.get_all_values()\n"
        self.assertEqual(
            [(r["book"], r["tab"]) for r in by_method(analyze(only_in_lambda), "get_all_values")], [(None, None)]
        )

    def test_reverse_environment_alias_chain_keeps_env_name(self):
        lines = ["import os", "e0 = os.getenv('BOOK_ID')"]
        lines += [f"e{i} = e{i - 1}" for i in range(80, 0, -1)]
        lines.append("gc.open_by_key(e80)")
        refs = by_method(analyze("\n".join(lines)), "open_by_key")
        self.assertEqual([(r["book"], r["env_names"]) for r in refs], [(None, ["BOOK_ID"])])

    def test_shadowed_client_parameter_blocks_aliases_in_worklist(self):
        source = (
            "import gspread\n"
            "def helper(gc):\n"
            "    gc = gspread.authorize(creds)\n"
            "    other = gc\n"
            "    other.open('T')\n"
            "    gc.open('T2')\n"
        )
        self.assertEqual(by_method(analyze(source), "open"), [])

    def test_assignments_in_another_scope_still_bind_by_name(self):
        source = (
            "def helper():\n"
            "    wb = gc.open_by_key('syntheticbook1234567890')\n"
            "    ws = wb.worksheet('Roster')\n"
            "ws.get_all_values()\n"
        )
        refs = by_method(analyze(source), "get_all_values")
        self.assertEqual([(r["book"], r["tab"]) for r in refs], [("syntheticbook1234567890", "Roster")])

    def test_constants_resolve_through_names_defined_later(self):
        book = "syntheticbook1234567890"
        lines = ["def read():", "    gc.open_by_key(ALIAS).worksheet(TAB).get_all_values()"]
        lines += ["ALIAS = c400", "TAB = TABS['main']"]
        lines += [f"c{i} = c{i - 1}" for i in range(400, 0, -1)]
        lines += [f"c0 = '{book}'", "TABS = {'main': NAME}", "NAME = 'Roster'"]
        refs = by_method(analyze("\n".join(lines)), "get_all_values")
        self.assertEqual([(r["book"], r["tab"], r["resolved"]) for r in refs], [(book, "Roster", True)])

    def test_constants_without_one_value_stay_unresolved_through_aliases(self):
        book = "syntheticbook1234567890"
        cases = {
            "two values later": f"ALIAS = BASE\nBASE = '{book}'\nBASE = 'syntheticbook1234567891'\n",
            "replaced by a call": f"ALIAS = BASE\nBASE = '{book}'\nBASE = load()\n",
            "unpacked over": f"ALIAS = '{book}'\nALIAS, *rest = load()\n",
            "credential": f"ALIAS = TOKEN\nTOKEN = '{book}'\n",
            "parameter": f"ALIAS = BASE\nBASE = '{book}'\ndef f(BASE): pass\n",
            "deleted": f"ALIAS = BASE\nBASE = '{book}'\ndel BASE\n",
            "cycle": "ALIAS = BASE\nBASE = ALIAS\n",
            "grows": "ALIAS = BASE\nBASE = 'syntheticbook'\nBASE = BASE + '1234567890'\n",
        }
        for name, source in cases.items():
            with self.subTest(name=name):
                refs = by_method(analyze(source + "gc.open_by_key(ALIAS)\n"), "open_by_key")
                self.assertEqual([(r["book"], r["resolved"]) for r in refs], [(None, False)])

    def test_deep_attribute_chain_does_not_recurse(self):
        source = "x" + ".a" * 3000 + ".get('A1')"
        self.assertIsInstance(analyze(source), list)

    def test_syntax_error_is_reported_to_caller(self):
        with self.assertRaises(SyntaxError):
            analyze("def broken(:")


if __name__ == "__main__":
    unittest.main()
