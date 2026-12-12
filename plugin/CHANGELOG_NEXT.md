<!-- Next plugin release changelog. Claude Code writes the user-facing notes here with each plugin change; the release workflow uses it as the changelog, then resets this file. Empty => the release falls back to the commit message. -->
- Fixed the tray icon crashing with an error dialog while a job was running.
- A Claude pass started without an API key now stops at once with a plain "no Claude API key" message saying where to add one, instead of an obscure authentication error.
