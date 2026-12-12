<!-- Next plugin release changelog. Claude Code writes the user-facing notes here with each plugin change; the release workflow uses it as the changelog, then resets this file. Empty => the release falls back to the commit message. -->

- Fixed "Re-apply filters" failing on films whose visual pass ran on the local model before Claude was the default ("no saved frame observations"). Re-apply now reads whatever the film's own last scan saved.
