contextforge

Turn any Python project into a compact, LLM-ready context.md for Claude or ChatGPT.

Author: gbkomi
License: MIT
Version: 1.0.1

What it does

contextforge.py is a single Python file you drop into any project. Run it and it builds one Markdown file you can paste into Claude or ChatGPT. It does not dump your whole codebase. It picks the important parts: project tree, one-line summary per file, signatures and docstrings of classes and functions, key code snippets only for the most important files, dependencies, entry points, and most-imported modules.

A budget keeps the output small so it fits in any LLM context window.

Works on a local folder or a public GitHub URL. No pip install needed. Python 3.8+.

How to use

Copy contextforge.py into your project and run:

python contextforge.py .

That scans the current folder and prints context.md to the screen.

Common examples

Scan a folder and save to a file:
python contextforge.py myproj -o context.md

Limit the output to about 8,000 tokens:
python contextforge.py . --budget 8k -o context.md

Focus only on files relevant to a question:
python contextforge.py . --ask "how does authentication work?" --budget 8000

Analyze a public GitHub repository:
python contextforge.py https://github.com/psf/requests --ask "where are retries handled?"

Only include certain paths, skip the rest:
python contextforge.py . --include "src/*" --exclude "tests,docs"

What you get

A Markdown file with these sections: Overview, Project structure, Dependencies, Architecture, Key files, Other files, Omitted, and Question (if you used --ask).

Options

source: local path or GitHub URL (default: current folder)
-a, --ask TEXT: focus on files relevant to this question
-b, --budget SIZE: output limit, examples 8000, 12k, 40000c, or 0 for unlimited (default 24k)
-i, --include GLOB: only analyze Python files matching GLOB
-x, --exclude GLOB: skip paths matching GLOB
-o, --output FILE: write to FILE instead of stdout
--ref NAME: GitHub branch, tag, or commit
--token TOKEN: GitHub token, or set GITHUB_TOKEN
--max-files N: max Python files to read
--max-file-kb N: skip files larger than N KB (default 300)
--no-gitignore: do not honor the project's .gitignore
--no-redact: do not mask secrets found in source files
-q, --quiet: no statistics on stderr
--about: show author and license
--version: show version

Secrets are hidden by default

contextforge masks API keys, tokens, private keys, and password-like strings before they end up in your prompt. The output shows REDACTED in their place. Use --no-redact if you know what you are doing.

Offline by default

Local analysis uses only the Python standard library and never touches the network. Only a GitHub URL triggers HTTP requests, and only for the files that are actually needed.

Requirements

Python 3.8 or newer. No external packages. Works on Windows, Linux, macOS, Termux.

Also by gbkomi

xray, single-file zero-dependency static analysis for Python projects:
https://github.com/gbkomi/xray

License

MIT (c) gbkomi
