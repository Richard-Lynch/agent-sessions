"""Made-up text to measure the preview's soft-wrap rejoining: prose that joins, code that does not.

Nothing here is copied from a session. `PARAGRAPHS` are technical prose in several languages;
`CODE_BLOCKS` are code in several languages, where a line holding `{pad}` is filled with words up
to the screen's width, so that the line below it is a row main's rule would have joined.
"""

import textwrap
from itertools import pairwise

from agent_sessions.claude import display, screen

WIDTHS = (80, 100, 120, 160)

PARAGRAPHS = (
    (
        "The first half is fine; the second half needs another look before merge, because"
        " the retry loop calls fetch_all() twice and the second call sees a stale cache. "
        "I set timeout = 30 in the config and the suite still took 12 minutes, which "
        "costs about $5 a month on the small runners, so see the notes [1] and the list "
        "(above) of open items for the details."
    ),
    (
        "The file(s) below changed and the test(s) for them were run again today. Nothing"
        " in https://example.invalid/search?x=1&y=2 moved, and the long link "
        "https://example.invalid/a/very/long/path/that/keeps/going/and/going/on/yet?x=1 "
        "is only quoted. Open 14 of 31 items remain: 3 blocked, 9 waiting for review, 2 "
        "not started."
    ),
    (
        "Return values are checked at the call site, and import errors are reported once "
        "per run. Print statements were removed from the hot path; class names follow the"
        " module they live in. Function names stay short: the long ones were renamed in 7"
        " places, as listed here:"
    ),
    (
        "Der Dienst startet nach dem Neustart wieder von selbst; die Konfiguration wird "
        "dabei nicht neu gelesen, weshalb eine geänderte Zeitüberschreitung erst nach dem"
        " nächsten vollständigen Durchlauf wirksam wird. Größere Änderungen müssen daher "
        "über die Pipeline laufen."
    ),
    (
        "Le service redémarre tout seul après la mise à jour ; la configuration n'est pas"
        " relue, ce qui explique pourquoi le délai d'attente modifié ne compte qu'après "
        "le prochain passage complet. Les changements plus importants passent donc par la"
        " chaîne de déploiement."
    ),
    (
        "Η υπηρεσία επανεκκινείται μόνη της μετά την ενημέρωση· οι ρυθμίσεις δεν "
        "διαβάζονται ξανά, γι' αυτό η αλλαγμένη χρονική υπέρβαση ισχύει μόνο μετά την "
        "επόμενη πλήρη εκτέλεση. Οι μεγαλύτερες αλλαγές περνούν από τη γραμμή παραγωγής."
    ),
    (
        "To rebuild, run make build and then check that the output has the same size; if "
        "the sizes differ, compare the two with a diff tool, and note that the cache key "
        "= hash of inputs, so a changed lockfile always forces a full build. The result: "
        "4 targets, 2 warnings, 0 errors."
    ),
    (
        "In the end the migration took 3 passes: the first moved the rows, the second "
        "fixed the indexes (about 40 of them), and the third removed the old columns. "
        "Rollback is possible until step 2 finishes; after that the only way back is the "
        "snapshot taken at 09:30."
    ),
    (
        "Timings in seconds: 1.5, 2.25, 3.75, 10.5, 12.125, 14.0, 21.5 and 33.25 for the "
        "eight runs; the totals were 120, 240, 360 and 480, which is 4 x 120 = 480 in the"
        " end. Return the list when it is empty, import the module lazily, print the "
        "summary once, and function names should say what they do: fetch_all(), "
        "load_config() and run()."
    ),
    (
        "Class names, return codes and import paths all changed in this release: class "
        "Foo became FooClient, return code 2 now means retry, and import paths moved from"
        " a.b to a.b.c in 42 places; print the diff to check them, then function calls "
        "like f(x) still work."
    ),
)

# Each block is lines of code; a `{pad}` is replaced by words so the line is `width` wide.
CODE_BLOCKS = {
    "python": (
        "def handle(request, retries=3):",
        '    log.info("{pad}")',
        "    result = fetch(request)",
        "    return result",
        '    print("{pad}")',
        "    import os",
    ),
    "python bare": (
        "import os, sys, json, re, time, collections, typing, dataclasses, pathlib",
        "from pathlib import Path",
        "x = compute(alpha, beta)",
        "return x",
    ),
    "javascript": (
        "const total = items.reduce((a, b) => a + b.price, 0);",
        'console.log("{pad}");',
        "if (total > limit) {",
        "  throw new Error(msg);",
        "}",
        "export default total;",
    ),
    "go": (
        "func Run(ctx context.Context, args []string) error {",
        '    fmt.Println("{pad}")',
        "    if err := load(ctx); err != nil {",
        "        return err",
        "    }",
        "    return nil",
        "}",
    ),
    "rust": (
        "fn main() -> Result<(), Box<dyn Error>> {",
        '    println!("{pad}");',
        "    let config = load()?;",
        "    run(config)?;",
        "    Ok(())",
        "}",
    ),
    "shell": (
        "git push origin main --force-with-lease --follow-tags --atomic {pad}",
        "docker run --rm -it -v $PWD:/work -w /work --network host image {pad}",
        "echo done",
        "cd /tmp && make clean && make all",
        "pip install --upgrade --no-cache-dir -r requirements.txt {pad}",
    ),
    "sql": (
        "SELECT id, name, email FROM users WHERE active = 1 AND age > 18 {pad};",
        "UPDATE users SET active = 0 WHERE seen < 7 {pad};",
        "DELETE FROM sessions WHERE expires < now();",
        "CREATE INDEX idx_users_email ON users (email);",
    ),
    "yaml": (
        "name: build-and-test-pipeline-for-the-main-branch-with-extra-checks-{pad}",
        "on: push",
        "jobs:",
        "  build: runs-on-ubuntu-latest-with-a-very-long-runner-label-{pad}",
        "  test: needs-build-and-everything-else-that-is-listed-above-{pad}",
        "  lint: ok",
    ),
    "json": (
        '{"name": "pipeline", "version": "1.0.0", "description": "{pad}",',
        '"scripts": {"build": "make build", "test": "make test", "lint": "{pad}",',
        '"private": true}',
    ),
    "c": (
        "int main(int argc, char **argv) {",
        '    printf("{pad}\\n");',
        "    for (int i = 0; i < argc; i++) {",
        "        total += atoi(argv[i]);",
        "    }",
        "    return 0;",
        "}",
    ),
}


def paragraph_rows(text: str, columns: int) -> list[str]:
    """`text` wrapped as Claude Code draws a reply on a screen `columns` wide."""
    return textwrap.wrap(
        text, columns, initial_indent="⏺ ", subsequent_indent="  ", break_long_words=False
    )


def code_rows(lines: tuple[str, ...], columns: int) -> list[str]:
    """A block's rows, each `{pad}` filled with words to the width of the screen."""
    words = [
        "the",
        "quick",
        "brown",
        "fox",
        "jumps",
        "over",
        "the",
        "lazy",
        "dog",
        "and",
        "keeps",
        "running",
        "far",
        "away",
        "from",
        "here",
    ]
    out = ["⏺ A snippet:"]
    for line in lines:
        if "{pad}" not in line:
            out.append("  " + line)
            continue
        room = columns - 2 - len(line.replace("{pad}", ""))
        pad, i = "", 0
        while len(pad) < room:
            pad += (" " if pad else "") + words[i % len(words)]
            i += 1
        out.append("  " + line.replace("{pad}", pad[:room]))
    return out


def shown_rows(rows: list[str], columns: int) -> list[str]:
    """What the pane draws for `rows` on a screen `columns` wide, the rules left out."""
    rule = "─" * columns
    rendered = screen.render("\r\n".join([*rows, rule, "❯ x", rule]).encode(), columns=columns)
    shown = display.pane(rendered, columns=1000, lines=500, colour=False)
    return [row for row in shown if not row.startswith(("─", "❯ x"))]


def eligible(rows: list[str], columns: int) -> int:
    """The row pairs that the plain rule (a first word that cannot fit above) would join."""
    count = 0
    for above, row in pairwise(rows):
        first = row.split()[0] if row.split() else ""
        same = len(above) - len(above.lstrip()) == len(row) - len(row.lstrip()) - (
            2 if above.startswith("⏺") else 0
        )
        count += bool(first) and same and len(above) + 1 + len(first) > columns
    return count


def join_rates() -> tuple[tuple[int, int], tuple[int, int]]:
    """(joined, wrap points) for the prose; (kept apart, eligible pairs) for the code."""
    joined = points = apart = pairs = 0
    for columns in WIDTHS:
        for text in PARAGRAPHS:
            rows = paragraph_rows(text, columns)
            points += len(rows) - 1
            joined += len(rows) - len(shown_rows(rows, columns))
        for lines in CODE_BLOCKS.values():
            rows = code_rows(lines, columns)
            wanted = eligible(rows, columns)
            moved = len(rows) - len(shown_rows(rows, columns))
            pairs += wanted
            apart += wanted - min(max(moved, 0), wanted)
    return (joined, points), (apart, pairs)
