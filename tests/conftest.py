"""Shared pytest fixtures."""

from pathlib import Path

import pytest


@pytest.fixture
def mock_nested_dir(tmp_path: Path) -> Path:
    """Create a generic nested directory structure for file search tests.

    **Structure:**
    ```
        tmp_path/
        ├── root_file.txt
        ├── root_script.py
        ├── root_image.jpg
        ├── folder_a/  (Depth 1)
        │   ├── a_file.txt
        │   ├── a_image.png
        │   └── folder_b/  (Depth 2)
        │       ├── b_file.txt
        │       ├── b_script.PY (Mixed case extension)
        │       └── folder_c/  (Depth 3)
        │           └── c_file.log
        └── folder_x/ (Depth 1)
            └── x_file.txt
    ```
    """
    # Root files
    (tmp_path / "root_file.txt").touch()
    (tmp_path / "root_script.py").touch()
    (tmp_path / "root_image.jpg").touch()

    # Depth 1
    folder_a = tmp_path / "folder_a"
    folder_a.mkdir()
    (folder_a / "a_file.txt").touch()
    (folder_a / "a_image.png").touch()

    folder_x = tmp_path / "folder_x"
    folder_x.mkdir()
    (folder_x / "x_file.txt").touch()

    # Depth 2
    folder_b = folder_a / "folder_b"
    folder_b.mkdir()
    (folder_b / "b_file.txt").touch()
    (folder_b / "b_script.PY").touch()

    # Depth 3
    folder_c = folder_b / "folder_c"
    folder_c.mkdir()
    (folder_c / "c_file.log").touch()

    return tmp_path
