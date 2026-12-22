"""GAS samples that both the disclosure tests and the inventory tests read."""


def changed_through_another_name(book):
    """{how: code} that puts another book into C.ID without naming C.ID in a plain assignment."""
    return {
        "an alias": f"const a = C; a.ID = '{book}';",
        "a copied alias": f"const a = C; const b = a; b['ID'] = '{book}';",
        "Object.assign on an alias": f"const a = C; Object.assign(a, {{ID: '{book}'}});",
        "an array pattern": f"[C.ID] = ['{book}'];",
        "an object pattern": f"({{id: C.ID}} = {{id: '{book}'}});",
        "a loop": f"for (C.ID of ['{book}']) f();",
        "a function": f"function g(x) {{ x.ID = '{book}'; }} g(C);",
        "a callback": f"[C].forEach(x => {{ x.ID = '{book}'; }});",
        "a holder": f"const h = {{c: C}}; h.c.ID = '{book}';",
        "an unknown function": f"lib.same(C).ID = '{book}';",
        "a Map": f"const m = new Map([['a', C]]); m.get('a').ID = '{book}';",
        "a changed Map": f"const m = new Map(); m.set('a', C); m.get('a').ID = '{book}';",
        "defineProperty": f"Object.defineProperty(C, 'ID', {{value: '{book}'}});",
    }
