# F2 CLI fixture

A standalone Python standard-library CLI with two commands:

```sh
python cli.py add "a short note"
python cli.py list
python cli.py --file other.json add "another note"
```

The data file is a UTF-8 JSON array of strings, defaulting to `notes.json`
in the current directory. A missing file is treated as an empty list;
`add` creates it. Invalid existing data produces an argparse error and is
left unchanged.

Run the repository's `tests.unit.test_eval_fixture_f2_cli` test to copy this
fixture to a temporary directory and run `python -m unittest` there.
