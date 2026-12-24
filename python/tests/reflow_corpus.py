"""Made-up text to measure the preview's soft-wrap rejoining: prose that joins, code that does not.

Nothing here is copied from a session. `PARAGRAPHS` are technical prose in several languages;
`CODE_BLOCKS` are code in several languages, where a line holding `{pad}` is filled with words up
to the screen's width, so that the line below it is a row main's rule would have joined.
"""

from itertools import pairwise

from agent_sessions.claude import display, screen

WIDTHS = (80, 100, 120, 160)

PARAGRAPHS = (
    (
        "The loader calls fetch_all(client, urls) first, then parse(text, strict=True) on every "
        "page, and merge(left, right, key) once both are done; at the end save(path, data, mode) "
        "writes the result, so none of the four calls needs the others to finish first."
    ),
    (
        "To see what the tool would do, pass --dry-run and --verbose together; it then prints "
        "every step without touching anything, and --quiet hides the rest unless something "
        "fails with a non-zero exit code."
    ),
    (
        "If usage > 80% the pool moves on, and if a < b the earlier reset wins. So x -> y when "
        "the quota is 5 and a >= b holds; otherwise y => x applies, and nothing else changes "
        "for the run."
    ),
    (
        "서비스는 업데이트 후에 저절로 다시 시작되지만 설정은 다시 읽지 않으므로 바뀐 시간 제한은 "
        "다음 전체 실행부터 적용됩니다. 더 큰 변경은 배포 파이프라인을 거쳐야 하며 검토가 끝난 "
        "뒤에만 반영됩니다."
    ),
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
        "git push origin main --force-with-lease --follow-tags --atomic {flags}",
        "docker run --rm -it -v $PWD:/work -w /work --network host image {flags}",
        "echo done",
        "cd /tmp && make clean && make all",
        "pip install --upgrade --no-cache-dir -r requirements.txt {flags}",
    ),
    "sql": (
        "SELECT id, name, email FROM users WHERE active = 1 AND age > 18 AND id IN ({ids});",
        "UPDATE users SET active = 0 WHERE seen < 7 AND id IN ({ids});",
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


def wrapped(text: str, columns: int, first: str, rest: str) -> list[str]:
    """`text` wrapped greedily at spaces to `columns` cells, the way Claude Code draws a reply."""
    rows: list[str] = []
    current, empty = first, True
    for word in text.split():
        if empty:
            current, empty = current + word, False
        elif display.width(f"{current} {word}") > columns:
            rows.append(current)
            current = rest + word
        else:
            current = f"{current} {word}"
    rows.append(current)
    return rows


def paragraph_rows(text: str, columns: int) -> list[str]:
    """`text` wrapped as Claude Code draws a reply on a screen `columns` wide."""
    return wrapped(text, columns, "⏺ ", "  ")


_FILLERS = {
    "pad": ["the", "quick", "brown", "fox", "jumps", "over", "the", "lazy", "dog", "and", "runs"],
    "ids": [f"col_{n}," for n in range(40)],
    "flags": [f"--flag-{n}=1" for n in range(40)],
}


def code_rows(lines: tuple[str, ...], columns: int) -> list[str]:
    """A block's rows; `{pad}` (words), `{ids}` (column names) and `{flags}` (options) are filled
    in up to the width of the screen."""
    out = ["⏺ A snippet:"]
    for line in lines:
        kind = next((k for k in _FILLERS if "{" + k + "}" in line), None)
        if kind is None:
            out.append("  " + line)
            continue
        room = columns - 2 - len(line.replace("{" + kind + "}", ""))
        fill, i = "", 0
        while len(fill) < room:
            fill += (" " if fill else "") + _FILLERS[kind][i % len(_FILLERS[kind])]
            i += 1
        out.append("  " + line.replace("{" + kind + "}", fill[:room].rstrip(",")))
    return out


# Prose around code in one reply: ("p", text) a paragraph, ("b", text) a list item, ("c", line) a
# line of code, ("", "") a blank row. Each prose item wraps; every other row stays as it is.
LONG = (
    "keep the open items in mind while you work through them one at a time, and say so in "
    "the notes if anything in the list turns out to be wrong or out of date before the end"
)
MIXED_BLOCKS = {
    "command in the middle bullet": (
        ("b", "First read the notes carefully and " + LONG),
        ("b", "Then run make check --fix --all once more and " + LONG),
        ("b", "Finally commit the change with a message that says why, and " + LONG),
    ),
    "x = 3 in a bullet": (
        ("b", "First read the notes carefully and " + LONG),
        ("b", "Result: x = 3 for every run we made, which matches the table above and " + LONG),
        ("b", "Then say so in the notes, and " + LONG),
    ),
    "command between paragraphs": (
        ("p", "Before the release, run the checks once more and " + LONG),
        ("c", "make check --fix --all"),
        ("p", "After that the release can go out, and " + LONG),
    ),
    "command right under a paragraph": (
        ("p", "Before the release, run the checks once more and " + LONG),
        ("c", "make check --fix --all"),
        ("", ""),
        ("p", "After that the release can go out, and " + LONG),
    ),
}


def mixed_rows(items: tuple[tuple[str, str], ...], columns: int) -> tuple[list[str], list[str]]:
    """The screen rows of `items` at `columns`, and the rows the pane should show for them."""
    rows: list[str] = []
    expected: list[str] = []
    for n, (kind, text) in enumerate(items):
        lead = "⏺ " if n == 0 else "  "
        if kind == "p":
            rows += wrapped(text, columns, lead, "  ")
            expected.append(text)
        elif kind == "b":
            rows += wrapped(text, columns, "  - ", "    ")
            expected.append("- " + text)
        elif kind == "c":
            rows.append("  " + text)
            expected.append(text)
        else:
            rows.append("")
    return rows, expected


def mixed_result(items: tuple[tuple[str, str], ...], columns: int) -> tuple[int, int, int]:
    """(wrap points, joined, wrongly joined) for a mixed block on a screen `columns` wide."""
    rows, expected = mixed_rows(items, columns)
    shown = [row.strip().removeprefix("⏺ ") for row in shown_rows(rows, columns) if row.strip()]
    logical = len(expected)
    points = len([row for row in rows if row.strip()]) - logical
    extra = len(shown) - logical  # rows not joined that should have been
    texts = " ".join(shown)
    wrong = int(texts != " ".join(expected) and extra <= 0)
    return points, points - max(extra, 0), wrong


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
        for items in MIXED_BLOCKS.values():
            found, merged, _wrong = mixed_result(items, columns)
            points += found
            joined += merged
        for lines in CODE_BLOCKS.values():
            rows = code_rows(lines, columns)
            wanted = eligible(rows, columns)
            moved = len(rows) - len(shown_rows(rows, columns))
            pairs += wanted
            apart += wanted - min(max(moved, 0), wanted)
    return (joined, points), (apart, pairs)
