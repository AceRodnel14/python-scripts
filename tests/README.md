# Python checks

Run the suite from the repository root with Python 3.11 or newer and uv.

```sh
uv run --locked pytest
uv run --locked pytest tests/test_file_organizer.py -q
uv run --locked pytest tests/test_media.py -k failure
```

The test modules take pytest arguments. Pass a file path to select one module, `-q` for concise output, or `-k EXPRESSION` to select tests by name.

| Module | Coverage |
| --- | --- |
| [`test_entry_points.py`](test_entry_points.py) | Command-line help for each tool. |
| [`test_file_organizer.py`](test_file_organizer.py) | Destination conflicts, reports, dry runs, and reruns. |
| [`test_immich.py`](test_immich.py) | Album response validation, dry runs, and folder reuse. |
| [`test_interfaces.py`](test_interfaces.py) | Textual views and the Streamlit viewer. |
| [`test_jira.py`](test_jira.py) | Pagination and report preservation when a request fails. |
| [`test_media.py`](test_media.py) | ExifTool status handling and destination conflicts. |
