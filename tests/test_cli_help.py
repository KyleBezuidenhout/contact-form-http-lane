"""The CLI surface: argparse must be able to render its own help.

argparse %-formats help strings, so a bare `%token%` in the create/copy help
aborted the subcommand with ``ValueError: unsupported format character``.
"""


def test_every_subcommand_help_renders_percent_tokens(capsys):
    """argparse %-formats help strings, so a bare `%token%` in the create/copy
    help aborted `--help` with ``ValueError: unsupported format character``.
    Derived from the parser itself, so a new subcommand cannot slip past."""
    import re

    import pytest

    import run_http_lane

    with pytest.raises(SystemExit):
        run_http_lane.main(["bogus"])        # argparse prints the real choices
    err = capsys.readouterr().err
    subs = re.findall(r"'([a-z]+)'", err.split("choose from")[-1])
    assert "create" in subs                  # prove the choices were parsed

    rendered = ""
    for sub in subs:
        with pytest.raises(SystemExit) as e:
            run_http_lane.main([sub, "--help"])
        assert e.value.code == 0, sub
        rendered += capsys.readouterr().out
    assert "%token%" in rendered
