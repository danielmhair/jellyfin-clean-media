<!-- Next plugin release changelog. Claude Code writes the user-facing notes here with each plugin change; the release workflow uses it as the changelog, then resets this file. Empty => the release falls back to the commit message. -->

- The tray icon no longer floods you with pop-ups: job notifications are combined into at most one a minute ("5 jobs finished, 1 failed…"), and instant re-apply jobs don't notify at all. The worker going offline and Claude pausing still notify straight away.
