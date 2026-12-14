# Sphinx configuration. Build with `make docs` from the repository root.
# https://www.sphinx-doc.org/en/master/usage/configuration.html

project = "TableTalk"
author = "William Bates"
copyright = "2026, William Bates"
release = "0.9.0"

extensions = ["myst_parser"]
myst_enable_extensions = ["colon_fence", "deflist", "tasklist"]
myst_heading_anchors = 3

root_doc = "index"
source_suffix = {".md": "markdown"}
exclude_patterns = ["_build", "Thumbs.db", ".DS_Store"]

html_theme = "furo"
html_title = "TableTalk"
html_static_path: list[str] = []
html_theme_options = {
    "source_repository": "https://github.com/wtbates99/tabletalk/",
    "source_branch": "main",
    "source_directory": "docs/",
    "navigation_with_keys": True,
}
