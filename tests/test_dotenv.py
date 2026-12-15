"""The .env loader: inline comments are not part of a value."""
import os

from frontdoor.__main__ import _load_dotenv, parse_dotenv_value


def test_values():
    assert parse_dotenv_value("               # where RELEASES.md go") == ""
    assert parse_dotenv_value("120") == "120"
    assert parse_dotenv_value("./work/x.sqlite3   # shared by ALL versions") == "./work/x.sqlite3"
    assert parse_dotenv_value("v1            # v1 | v2") == "v1"
    assert parse_dotenv_value("https://h/x#frag") == "https://h/x#frag"  # no space before #
    assert parse_dotenv_value('"a # not a comment"  # comment') == "a # not a comment"
    assert parse_dotenv_value("'single'") == "single"
    assert parse_dotenv_value("") == ""
    assert parse_dotenv_value("tab\t# c") == "tab"


def test_load(tmp_path, monkeypatch):
    env = tmp_path / ".env"
    env.write_text("# header\nDOTENV_T_A=               # only a comment\n"
                   "DOTENV_T_B=keep   # note\nDOTENV_T_C=\"q # q\"\n")
    for k in ("DOTENV_T_A", "DOTENV_T_B", "DOTENV_T_C"):
        monkeypatch.delenv(k, raising=False)
    _load_dotenv(str(env))
    assert os.environ["DOTENV_T_A"] == ""
    assert os.environ["DOTENV_T_B"] == "keep"
    assert os.environ["DOTENV_T_C"] == "q # q"
