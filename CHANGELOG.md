# Changelog

Every release of Clean Media, newest first. The worker and the Jellyfin plugin
are released together as a matched pair: each version below is one git tag
(`vX.Y.Z`) containing both, and the plugin is published as `X.Y.Z.0`. To run a
specific version, check out its tag (or download its GitHub Release) and install
the matching plugin from `manifest.json`.

New entries are added automatically by the release workflow from the notes in
`plugin/CHANGELOG_NEXT.md`. The same notes appear on the repo's
[Releases page](../../releases) and in `manifest.json`.

<!-- releases -->
## 0.2.48.0 — 2027-01-01

A subtitle read that gets cut off by a network drive is now noticed and retried. Before, it could be saved as a finished result with few or no swear words found. Empty subtitle files left behind by this are ignored, so running the subtitle pass again on those films now works.

## 0.2.47.0 — 2027-01-01

Swear words are now found from the film's dialogue subtitles on discs that also carry commentary or pop-up trivia subtitles. Before, the commentary or trivia could be read instead, so real swear words were missed and wrong ones were flagged. To redo a film that was affected, delete the saved `.eng.srt` file beside it and run its subtitle pass again.

## 0.2.46.0 — 2027-01-01

When your Claude account reaches its monthly spending limit, Claude work now pauses and waits for you to press Resume. Before, the limit could go unrecognised and every queued Claude job would fail one after another.

## 0.2.45.0 — 2026-12-21

- Claude Opus 5.6 and Sonnet 5.6 can now be chosen on the Advanced tab, and Opus 5.6 is the default for double-checks and the missed-word sweep. If you already saved a double-check model, pick Opus 5.6 there to switch. The per-film prices shown next to each frame model now match measured costs: Haiku 5.5 stays the recommended choice for scanning frames.

## 0.2.44.0 — 2026-12-21

- Reaching your Anthropic monthly spending limit now pauses the Claude work, the same as running out of credit, instead of failing every Claude job one after another. Once the limit resets (or you raise it), press Resume queue.

## 0.2.43.0 — 2026-12-21

- A subtitle pass whose read of the film drops partway over the network ("Error during demuxing: Invalid argument") now retries instead of failing.

## 0.2.42.0 — 2026-12-21

- Movie folders renamed to include an ID tag, like "Film (2014) [imdbid-tt1234567]", work again: clean copies are still written beside the film as "Film (2014) - Clean.mkv" instead of into a cleaned/ subfolder, and existing clean copies are still recognised as copies rather than analysed as films.

## 0.2.41.0 — 2026-12-21

- The Claude frame scan now asks only about the categories you have ticked. Fewer questions per frame was measurably more accurate in testing (about half the false alarms) and cheaper, and fewer findings means a cheaper double-check. Ticking a new visual category later needs a new frame scan for films already scanned. The "gore" category now means dark, brutal violence (severed parts, torture, a brutal killing with heavy blood), not an ordinary cut or bloody nose.

## 0.2.40.0 — 2026-12-20

- Fixed visual findings that spanned an entire film. A few films had a broken saved scene-cut list (one "scene" for the whole film), so every finding covered the whole film. Such a list is now recognised and rebuilt, and if a film has no detectable cuts (very dark films), short time windows are used instead. Re-applying filters fixes an already-scanned film without a new Claude scan.

## 0.2.39.0 — 2026-12-16

- The visual pass starts much sooner on films on a network share: finding the scene cuts now reads the film once instead of twice, and shows how far through the film it is instead of sitting on "detecting shots".

## 0.2.38.0 — 2026-12-12

- The tray icon no longer floods you with pop-ups: job notifications are combined into at most one a minute ("5 jobs finished, 1 failed…"), and instant re-apply jobs don't notify at all. The worker going offline and Claude pausing still notify straight away.
- Every pass that reads a whole film now shows how far it has got ("reading subtitles from the film: 43% of 5.4 GB"), so a slow network read no longer looks frozen. The speech pass reads the audio straight from the network share instead of copying the whole film to local disk first (the copy is now only a fallback if the direct read fails).

## 0.2.37.0 — 2026-12-12

- Fixed "Re-apply filters" failing on films whose visual pass ran on the local model before Claude was the default ("no saved frame observations"). Re-apply now reads whatever the film's own last scan saved.

## 0.2.36.0 — 2026-12-12

- DVD (image) subtitles are read with OCR several frames at a time (about 6 times faster), and the subtitle pass now shows how far it has got while it reads the film, instead of sitting on one percentage for many minutes.

## 0.2.35.0 — 2026-12-12

- The subtitle pass on films with DVD (image) subtitles starts in under a second instead of first reading the whole film just to pick the right track. On a slow network share that saved about 20 minutes per film.

## 0.2.34.0 — 2026-12-12

- Fixed visual passes queued from the library ignoring the "Visual pass runs on: Claude" setting: they quietly ran on the local model (and waited for the analysis hours) instead.
- Passes ticked together in the library's "Add to queue" dialog are now queued in the order shown, so the Claude double-check always runs after the scans and sweeps whose findings it checks.
- Much faster clean-copy renders for films on a network share. Renders now read the film and write the copy straight over the network. They used to copy the whole film to local disk first and copy the result back after, which could take over an hour on its own. The old way is now only a fallback, tried once if a direct render hits a network error.
- Renders can now be cancelled. Cancelling one used to do nothing, and it kept running.
- New: **the full filter list**, VidAngel-style: language (profanity, blasphemy, childish/crude, slurs, sexual references, violent talk, drug talk), sex (suggestive, implied, shown, assault), nudity (shown, implied), kissing (normal, passionate), immodesty, violence (no blood, graphic, gore, disturbing images), alcohol, smoking, illegal drugs, vulgar gestures, frightening scenes, and medical. A new **Filters** card on the Advanced tab has a checkbox for each.
- Each frame is checked for every category in one Claude request, and each film's dialogue in one read. Your ticks only decide what becomes a finding. So changing them costs nothing: **Re-apply** (on the Advanced tab for every film, or on a film's review page) rebuilds the findings from what was already seen and read, with no new scan. The categories beyond nudity, sex and kissing need the Claude frame scan.
- A scene that is several things at once (a bloody fight with a drink in hand) becomes one finding per category, so turning one filter off removes exactly that one.
- Word-list findings now carry their own category (blasphemy and childish words separate from profanity).
- When the Claude credit runs out, Claude jobs now **pause instead of failing**. A frame scan keeps its saved progress, local passes keep running, and the tray shows "Claude paused". Add credit, then **Resume queue**.
- A film's passes now run in the right order even when queued all at once: the missed-word sweep waits for that film's subtitle and speech passes, and the double-check waits for everything else.

## 0.2.33.0 — 2026-12-12

- Fixed the tray icon crashing with an error dialog while a job was running.
- A Claude pass started without an API key now stops at once with a plain "no Claude API key" message saying where to add one, instead of an obscure authentication error.

## 0.2.32.0 — 2026-12-12

- New, optional: **Claude analysis**. Add an Anthropic API key on the Advanced tab, and each film's review page gets a Claude bar. "Scan frames" runs the visual pass on Claude Haiku 5.5 in minutes instead of a day, for about $0.40 a typical film. "Double-check" sends only the flagged scenes and words to a bigger model (Opus 5.5 by default), which marks each one confirmed, rejected or unsure with a short reason. It catches misheard words and non-profane uses like "hell" about the afterlife. It never approves anything itself: you still decide, now with "Cut all confirmed" and "Leave all rejected" shortcuts. Every button shows its estimated price before you press it, the bar shows live progress and what each film has cost, and a pass stops at a per-film spending cap ($3 by default). Nothing leaves your machine unless you press one of these buttons or choose Claude as the default visual backend.
- New, optional: **Find missed words**. Claude (Opus 5.5) reads the film's whole dialogue, both the subtitles and the speech transcript, for swear words the word list missed: odd spellings, minced forms, and words the speech model softened ("God" heard as "gosh"). Each one it finds is added as a new undecided finding, timed to the spoken word wherever the transcript has it. About $0.25 a film; needs a profanity pass first.
- New: **parents' guide notes** per film. Paste what IMDb, Kids-In-Mind, Common Sense or Plugged In says (the review page links to each). The Claude passes use it as background about the whole film, never as proof about a single frame.
- New: a **system-tray icon** for the worker (`scripts\install-tray.ps1`, and added to startup automatically by `install-service.ps1`). It shows whether the worker is online, idle, busy (with the job and its progress) or paused. It pops up a note when a job finishes or fails, or when the worker stops answering. Right-click it to restart, pause, open review or view activity.
- Much faster review pages. The film list and the pages behind it no longer wait on a full walk of the media share, which used to take one to two minutes on a NAS, after every restart and every 30 minutes. The share is now rescanned in the background, many folders at once. Each film's review counts are remembered across restarts and re-read only when that film's findings change. The worker's health check now answers instantly even when Ollama is off (it took about 4 seconds), and a local visual pass no longer pays about 2 seconds per frame when Ollama is set to "localhost".
- Fixed review decisions being lost when you approved findings while a pass finished, or when two edits landed at once. Writes to a film's findings file are now serialized and atomic.
- Fixed re-running a profanity pass wiping every approve/reject you had already made on its words. Decisions now carry over to the same word at the same moment.
- Fixed the visual pass reporting success when it had actually failed to look at part of the film (dropped reads, unreachable hosts). It now stops with a clear error and saved progress, and a re-run fills in only the missing frames. A damaged shot cache or checkpoint is now rebuilt instead of breaking that film for good.
- Fixed a render that was interrupted leaving a broken "Clean" file that Jellyfin listed as playable. Renders now write to a temporary file and swap it in only when complete. Cancelling a render now stops ffmpeg, and cancelling while a film is being copied locally now stops the copy.
- Fixed the old per-job render route acting on findings nobody had approved yet.
- The worker's queue keeps running if it hits an unexpected error. It used to stop that queue lane silently until a restart.
- Saving settings from an older plugin page no longer resets settings it doesn't know about.

## 0.2.31.0 — 2026-10-02

- Fixed the Windows worker silently going dead after the PC woke from sleep — it stayed running but stopped answering anything, until someone noticed and restarted it. It now keeps answering through sleep and wake. Re-run `install-service.ps1 -Restart` once to pick this up.
- Fixed `install-service.ps1 -Restart` (and the Desktop icon's and the plugin's "Restart worker") sometimes reporting a restart without actually restarting anything, when the old worker had stopped answering. They now stop the old worker no matter what state it's in, and fail with a clear message if it won't die.

## 0.2.30.0 — 2026-09-12

- Fixed re-running a "Done" whisper or visual pass finishing suspiciously fast and changing nothing — the previous fix only stopped the queue from handing back the same old job, but whisper's own cached transcript and the visual pass's own saved progress were still silently reused underneath it. Re-running a pass now genuinely starts over for both.

## 0.2.29.0 — 2026-09-12

- Fixed a clean copy silently losing its audio's language tag and "default" marking whenever the render included a cut scene (not just a mute/blur) — Jellyfin would show the clean version's audio with no language and not pre-selected. The clean copy's audio is now tagged and marked default again, matching the original.

## 0.2.28.0 — 2026-09-12

- Queue tab: the Recent list no longer stops at 20 finished jobs — scroll down and it loads more, so your whole job history stays reachable.
- Fixed renders repeatedly failing with an ffmpeg mux/demux error when your media lives on a network share — a multi-hour render now reads and writes through local disk instead of streaming both directions over the share for hours straight, which is what a flaky share was silently dropping partway through. Only applies when the worker actually has to cross the network for your media; media that's already on local disk (e.g. the worker running on the same machine as your files) is unaffected and renders exactly as before.
- A render now runs at the same time as a subtitle/whisper or a visual scan instead of queuing behind them — it no longer shares that lane, since a render doesn't use the same resources.
- The "staging to local disk" / "copying to the network" steps of a render now show real progress instead of sitting at 0% until they finish.
- Fixed "Running now" showing only one job even when a render and a subtitle/whisper/visual pass were genuinely running at the same time — the other one was wrongly listed under "Up next" as if it hadn't started.
- Fixed the "Add passes" dialog telling you to "approve findings first" for a film you'd already fully reviewed, just because every finding was decided as "leave in" rather than cut. It now says there's nothing to render instead of implying the review was skipped.
- Re-running a pass that already completed ("Done") now actually re-analyzes the film instead of silently handing back the old result — previously it looked like it refreshed, but nothing had actually re-run.
- Fixed queueing a pass sometimes failing with a wrong, misleading "not found under media roots" message (the real cause was usually a slow request timing out) — it now shows the actual reason, and the request gets more time to finish so this shouldn't happen as often.

## 0.2.27.0 — 2026-09-05

## Loading feedback everywhere something used to just sit there

A lot of actions across the queue page and the review page used to give no
sign anything was happening until it suddenly finished — cancel/requeue/
reorder buttons in the queue, opening the film picker's search or collection
list, loading the Settings tab, the library switcher and waveform in the
review page, and a few more. They now show a spinner or a disabled/busy
state while the request is in flight, so a slow connection or a big library
reads as "working" instead of "stuck."

## Fixed: the "add a film" picker's dots didn't update after queuing

Queuing a pass from the film picker used to leave that film's progress dots
showing whatever they were before — you'd have to close and reopen the
picker to see it light up as running. The dots now refresh right after a
successful queue.

## The "add a film" picker's progress dots light up much faster

Opening the film picker (to queue a new analysis pass) used to check each
film's status one at a time — for a page of films that are mostly already
analyzed, that meant one file read after another before any dots would light
up, which could take a long time on a NAS share. The worker now checks
several films at once, so the dots fill in together instead of trickling in.

## Review clips now load much faster

Pressing play on a finding in the review page used to make you wait several
seconds to over ten before the clip would even start, because the worker
transcoded that scene on the CPU before sending any video back. It now uses
the same GPU encoder the clean-copy render already relies on, so a clip is
ready well before you'd notice the wait.

## Fixed: the queue tab got slower to load the more of your library you'd analyzed

The queue page polls the worker every few seconds while it's open, and that
poll used to fetch every job the worker had ever run — so after analyzing a
lot of films, each poll (and the "recent" list it renders) kept growing and
growing. The worker now only sends the finished jobs from your last 20 or so,
plus everything still queued or in progress, so the poll stays fast no matter
how much of your library you've analyzed.

## A profanity pass now waits its turn if it would fight the visual pass for the same GPU

A profanity (whisper) pass and a visual (VLM) pass already run at the same
time when they can. But if your only GPU is doing the visual pass, starting a
profanity pass on that same machine meant the two fought over one card
instead of genuinely running side by side. The profanity pass now waits (and
its queue entry says why) until the visual pass frees up this machine's GPU —
a second machine helping the visual pass over the network doesn't count, so
that case still runs the two in parallel as before.

## 0.2.26.0 — 2026-09-05

## A profanity pass and a visual pass can now run at the same time

The worker used to run one analysis job at a time no matter what it was, so
queuing a visual (VLM) pass for one film and a profanity (whisper) pass for
another meant the second just waited its turn. Now those two kinds of work run
in parallel automatically — visual analysis still runs one film at a time
(using every configured GPU host for that one film, same as before), and so
does profanity analysis, but the two no longer block each other.

## Fixed: some videos could never finish a profanity (whisper) pass

A handful of videos — ones spliced from more than one source, such as a DVD
rip with extra scenes cut into the main feature — always failed the whisper
profanity pass partway through, even after every retry, with an error
claiming a dropped network read. It wasn't actually the network: playback
software can read past the splice point fine, but a straight sequential
transcription trips on it every time. The transcription step now extracts
the audio with ffmpeg first, and if that comes up short, picks back up right
after the trouble spot and stitches the two pieces together, instead of
retrying the exact same read and failing the same way again. Re-queue the
audio pass on any film that previously failed this way.

## Fixed: one damaged review file could blank out the whole review page

If a single film's `.cleanmedia.json` review file was damaged — cut short by
an interrupted write, or edited by hand and left invalid — opening the review
page (or the collection grid's per-film progress dots) could fail for your
**entire library**, showing nothing at all instead of just that one film. A
damaged file is now reported as its own status ("unreadable") so every other
film still lists and opens normally. Opening *that* film's own review page no
longer shows a bare server error either — it names the exact file to fix and
explains that the film itself is untouched. And saving a review decision now
writes safely (to a temp file, then swapped in) instead of overwriting the
file in place, so a save interrupted by a worker restart can no longer leave
a half-written, damaged file behind in the first place.

## Fixed: freshly analyzed films could sit unlit for up to 30 minutes

If you ran the audio/visual analysis tool on a different machine than the one
running the worker (for example, over Tailscale to a GPU box), the review
grid's per-film progress dots could keep showing a film as "not analyzed" for
up to half an hour after analysis actually finished, because the nudge that
tells the worker to refresh could only ever reach a worker on the same
machine. The analysis tool now accepts `--worker-url` (or a
`CLEANMEDIA_WORKER_URL` environment variable) so it can reach a worker running
elsewhere, and prints why the nudge failed instead of failing silently.

## Render a clean copy from the review page

The review page now has a **Render clean copy** button in its header. You no
longer have to go back to the queue page to act on the findings you just
approved. It offers the same choice — overwrite the copy you have, or add
another one beside it — and the button turns into a progress readout while the
render runs.

## Type an exact time on the playhead clock

Click the time above the player and type where you want to be: `1:37.950`,
`12:04`, or plain seconds. Dragging gets you near a moment; placing a mute on
one word needs the moment itself.

## 0.2.25.0 — 2026-08-29

## Flagging while you watch the clean copy now works

Spotting a missed word while watching the "Clean" version is the normal way
things get found, but a flag made there used to be recorded against the clean
copy itself — and since every render rebuilds that copy from the film's approved
findings, the next render quietly threw the flag away. Flags now go on the film,
so they survive and are applied the next time you render.

If the copy you're watching has scenes cut out of it, the flagged moment is
shifted back to where it really is in the film rather than being taken at face
value. Copies rendered from now on record exactly what was cut, so that shift is
exact. For a copy made before this release there is no such record, so the
worker compares the two files' lengths instead: if they match, nothing was cut
and the timing is used as-is; if the copy is shorter and your approved cuts
account for the difference, those are used. When the numbers don't add up, the
flag still lands on the film but arrives **undecided** with a note explaining
why — a moment nobody can place shouldn't come pre-approved, since acting on it
would cut or mute the wrong scene.

Rendering also reads the film itself now, never a copy of a copy, so a re-render
applies everything you've approved and doesn't re-encode an encode.

## Rendering asks before overwriting a clean copy

When a clean copy already exists you now choose:

- **Overwrite "Clean"** — replace the copy you have.
- **Keep it, add "Clean 2"** — leave the old copy playable and add another
  version alongside it.

Either way the existing copy stays intact until the new one is finished, so a
render that fails part-way through can no longer leave you with a broken file
where a working clean copy used to be.

The queue page can now aim at a specific version of a film. A rendered clean
copy is an alternate version of the movie rather than a library entry of its
own, so it never showed up in the film list; films with more than one version
now get a picker, and the dialog tells you exactly which file the clean copy
will be written to before you add anything to the queue.

Opening a clean copy in the review page now opens the film it was made from —
that is where the findings live and where a decision has to land to survive the
next render.

## New Settings and Advanced tabs — configure the worker without a terminal

Media roots, the VLM host pool, what counts as nudity/suggestive/kissing for
each category, and profanity word options are now editable right from the
plugin's Settings and Advanced tabs — no more SSH/RDP into the worker machine
and re-running an install script. Changes take effect on the next analysis job,
no restart needed. Media roots gets its own folder browser so you can pick your
library location without typing a path by hand.

## Restart the worker from the plugin

A "Restart worker" button on the Settings page can now start or restart the
worker even if it's become unresponsive — and, on a fresh install, even if the
worker process is completely down. It's safe to use anytime: any analysis in
progress resumes automatically rather than starting over. This relies on a
small always-on helper that install-service now sets up alongside the worker
(macOS and Windows for this release; Linux support is still to come) — re-run
install-service once to pick it up on an existing install. It can be turned off
from the Advanced tab if you'd rather manage the worker yourself.

## 0.2.24.0 — 2026-08-29

Flagging while you watch the clean copy now works the way you'd expect.

Spotting a missed word while watching the "Clean" version is the normal way
things get found, but a flag made there used to be recorded against the clean
copy itself — and since every render rebuilds that copy from the film's approved
findings, the next render quietly threw the flag away. Flags now go on the
film, so they survive and are applied the next time you render.

If the copy you're watching has scenes cut out of it, the flagged moment is
shifted back to where it really is in the film, rather than being taken at face
value. Rendering also reads the film itself now, never a copy of a copy, so a
re-render applies everything you've approved and doesn't re-encode an encode.

Rendering when a clean copy already exists now asks what you want:

- **Overwrite "Clean"** — replace the copy you have.
- **Keep it, add "Clean 2"** — leave the old copy playable and add another
  version alongside it.

Either way the existing copy stays intact until the new one is finished, so a
render that fails part-way through can no longer leave you with a broken file
where a working clean copy used to be.

The queue page can now aim at a specific version of a film. A rendered clean
copy is an alternate version of the movie rather than a library entry of its
own, so it never showed up in the film list; films with more than one version
now get a picker, and the dialog tells you exactly which file the clean copy
will be written to before you add anything to the queue.

Opening a clean copy in the review page now opens the film it was made from —
that is where the findings live and where a decision has to land to survive the
next render.

## New Settings and Advanced tabs — configure the worker without a terminal

Media roots, the VLM host pool, what counts as nudity/suggestive/kissing for
each category, and profanity word options are now editable right from the
plugin's Settings and Advanced tabs — no more SSH/RDP into the worker machine
and re-running an install script. Changes take effect on the next analysis job,
no restart needed. Media roots gets its own folder browser so you can pick your
library location without typing a path by hand.

## Restart the worker from the plugin

A "Restart worker" button on the Settings page can now start or restart the
worker even if it's become unresponsive — and, on a fresh install, even if the
worker process is completely down. It's safe to use anytime: any analysis in
progress resumes automatically rather than starting over. This relies on a
small always-on helper that install-service now sets up alongside the worker
(macOS and Windows for this release; Linux support is still to come) — re-run
install-service once to pick it up on an existing install. It can be turned off
from the Advanced tab if you'd rather manage the worker yourself.

## 0.2.23.0 — 2026-08-28

fix(pkg): dump install.sh's own log on CI failure; avoid Rosetta translation

postinstall's SUDO_USER fallback worked (confirmed in the last CI failure's
system log: "[postinstall] installing for runner" printed correctly) -- the
actual failure is install.sh itself exiting 1 inside postinstall, which the
CI step couldn't show because the whole `installer` command dies before
reaching this script's later checks. Now dumps the tail of CleanMedia's own
install.log (what install.sh's stdout/stderr actually went to) alongside
the system install.log, so the next failure explains itself.

Also found and fixed a real, separate bug while reading that same log: the
package runs under Rosetta translation ("Distribution failed architecture
check... about to be re-executed as Intel") because distribution.xml never
declares which architectures it supports, and a script-only payload gives
productbuild nothing to infer from -- so it assumes Intel and translates the
whole install, postinstall included. A translated process's `uname -m`
reports the emulated architecture, not the real hardware, which could send
postinstall's Homebrew-prefix detection to /usr/local instead of
/opt/homebrew on real Apple Silicon. Fixed at the source (hostArchitectures
on distribution.xml's <options>) and defensively in postinstall (prefer
actual filesystem evidence -- which prefix already exists -- over uname -m).

One more bug this caught: the hostArchitectures comment used "--" as a
separator (this repo's usual style), which is invalid inside an XML comment
body and would have made every future pkg build silently malformed --
caught by actually parsing the generated XML, not just eyeballing it.

## 0.2.22.0 — 2026-08-28

Release plugin 0.2.21.0 [skip ci]

## 0.2.21.0 — 2026-08-27

- Windows: `install-service.ps1` now also adds a **"Clean Media Worker"**
  Desktop icon — the same status/restart/settings menu macOS got — and
  `-Restart` genuinely re-applies a changed `-MediaRoots`/`-VlmHosts` instead
  of silently ignoring them.

## 0.2.20.0 — 2026-08-27

- macOS: installing now adds a **"Clean Media Worker"** icon to the Desktop —
  double-click it any time to check whether the worker's running, restart it,
  change the media folder or add a second GPU machine, or view recent
  activity. `scripts/install-service.sh` gained a matching `--vlm-hosts` flag
  and `--restart` now actually re-applies changed settings instead of just
  kicking the existing process.
- The `.pkg` installer's progress window now closes itself when the install
  finishes successfully, and shows a clear "send this log to whoever gave you
  the installer" message (with the log file revealed in Finder) if it doesn't.

## 0.2.19.0 — 2026-08-27

- macOS: releases now also include `CleanMedia.pkg`, a native Installer.app
  wizard alternative to `CleanMedia.dmg` for friends who'd rather not open a
  Terminal window.

## 0.2.18.0 — 2026-08-27

- The review Studio now works properly on a phone: touch scrubbing and
  dragging, a Player/Findings tab switch that fits a phone screen, and +/-
  zoom buttons since there's no scroll wheel to zoom with.

## 0.2.17.0 — 2026-08-27

- The worker now checks for newer releases and shows an **Update now** button
  on the settings page when one's available — nothing is ever applied
  without that click.
- macOS: `scripts/install.sh` can now set the worker up as a background
  service (`scripts/install-service.sh`), and every release now includes a
  double-clickable `CleanMedia.dmg` installer for friends who'd rather not
  use a terminal.

## 0.2.16.0 — 2026-08-26

Fixed profanity analysis failing on large films from a network share. A big file's audio decode could get cut short by a momentary drop in the share connection — sometimes reporting the film as clean when only its opening minutes were actually checked, and on the largest films failing the job outright with no retry. Films above 1 GB on a network share are now copied to local disk first (resuming automatically if the copy itself is interrupted), decoded there, and the temporary copy is removed afterward — so an unreliable share no longer costs you a wasted multi-hour pass. Nothing to configure.

## 0.2.15.0 — 2026-08-26

The clean-copy migration command now finds your media on its own. It used to fail with "No usable media roots" unless you typed the path — and a NAS path's backslashes got mangled by the shell along the way. While the worker is running, the command now asks it where your films are, so you can just run scripts/migrate-clean-copies.sh (no path, preview) and again with --apply. You can still pass a path explicitly if you prefer (use single quotes around a \\NAS\... path).

- Fixed profanity analysis failing on large films stored on a network share with "Invalid argument … returned 22". Big files are now copied to local disk with a resumable copy before transcription, so an unreliable share that drops mid-read no longer fails the job. Dropped reads of smaller files are retried instead of failing, and a transcription that stops short of the film's full length is retried rather than being reported as clean.

## 0.2.14.0 — 2026-08-25

"Open in Jellyfin" now works when your media is on a NAS or network share. It was failing with "couldn't find that file in Jellyfin" whenever the worker sees a film by a different path than Jellyfin does (for example the worker reads it over a \\NAS share while Jellyfin has it mounted elsewhere). It now matches the film by its file name when the exact path doesn't line up, so the button reliably opens the movie — where the Clean version is ready to play.

Tidy up clean copies rendered before versions were supported. Older renders saved the clean copy into a "cleaned" subfolder, which Jellyfin can't offer as a version of the movie. A new maintenance command moves any such copies to the "<movie> - Clean" name beside the original, so they group as a selectable Clean version. Run scripts/migrate-clean-copies.sh to preview the moves, then again with --apply to perform them, and rescan your library. Only films that live in their own folder are moved; a flat library or a TV episode is left as-is.

## 0.2.13.0 — 2026-08-25

The "done" dots are now accurate for films analyzed earlier. A film that was analyzed in a past session — whose finished jobs have since been cleared from the queue — used to show its audio and visual passes as "not run". Those dots now read from the film's saved findings as well as the job list, so a completed pass shows as done even long after its job is gone.

New dot: whether a clean copy exists. Each film in "Add to queue" now has a fourth dot that lights up when a rendered clean copy is present — whether it's a "… - Clean" version beside the original or a file in the "cleaned" subfolder — so you can see at a glance which films you've already produced a clean copy for. The colour key above the list now includes it.

Smarter default passes when you add a film. Opening a film's "Add to queue" dialog now pre-selects the audio (whisper) and visual passes that haven't run yet — plus rendering a clean copy when there are approved findings ready — and leaves the subtitle pass unchecked, since the audio pass is the fuller profanity check. You can still tick or untick anything before adding.

## 0.2.12.0 — 2026-08-25

Move a queued job straight to the top or bottom. Each job in "Up next" now has move-to-top (⤒) and move-to-bottom (⤓) buttons, so you can jump a film to the front of the queue or push it to the back in one click — no dragging. The buttons grey out when a job is already at the top or bottom.

## 0.2.11.0 — 2026-08-24

The clean copy now shows up as a "Clean" version of the movie in Jellyfin. When a film lives in its own folder (the standard Jellyfin layout), the render now writes the clean copy right beside the original as a "… - Clean" file, which Jellyfin groups as a selectable version of that same movie — so you pick "Clean" in the player instead of hunting for a separate file, and the original is never modified. Films that aren't in their own folder (a flat library, or TV episodes) can't be grouped this way, so their clean copy still goes into a "cleaned" subfolder as before. After a render finishes, Clean Media asks Jellyfin to do a quick library scan so the new version appears on its own.

See where the clean copy went, and jump to it. Finished renders in the queue's "Recent" list now show where the clean copy was written (full path on hover) and have an "Open in Jellyfin" button that takes you straight to that film's page — where the Clean version is ready to play.

## 0.2.10.0 — 2026-08-24

See at a glance what's been analyzed. Each film in "Add to queue" now shows three small coloured dots — for the subtitle, audio (whisper), and visual passes — lit in the pass's colour when that analysis is done, faintly outlined when it hasn't run, and gently pulsing while a pass is running for that film. A small key above the list explains the colours. So you can scan a whole collection and tell what still needs work without opening each film.

Jump straight to review from the queue dialog. The per-film "Add to queue" dialog now has a "Review…" button that opens that film's findings editor directly, so you can go from picking passes to reviewing results in one click.

A queued render no longer looks like it's running. With a single graphics card only one job runs at a time, so a render you queue waits its turn behind an analysis pass. Previously, hiding a pass type with the "Show" filters could make that waiting render jump up to "Running now" and appear to be running when it wasn't. The queue now decides what's actually running from the real job state, so a render correctly stays in "Up next" until it truly starts, and filtering the view never changes whether something looks like it's running.

Tidier queue rows. Queue rows now have a consistent minimum height, so shorter entries no longer look cramped next to ones with a progress bar.

## 0.2.9.0 — 2026-08-21

Worker/plugin version handshake. The worker and plugin are now released together as a matched pair — one version, one download set — so you install a set that's known to work together. The plugin's settings page now checks the worker it connects to: if the two are out of step it shows a clear "version mismatch" warning that names which side is behind and the one command to fix it, instead of failing quietly. When they match you'll just see the worker version as before. Restart the worker after updating so it reports its new version.

Much faster visual analysis on small graphics cards. The vision pass now loads the whole model onto the GPU by default instead of leaving part of it on the CPU — measured about 3.8× faster on a 4 GB card. Nothing to configure; it just runs quicker.

Voice-only mute now previews correctly. When you set a finding to "Voice-only mute" and played it in the review page, the Cleaned preview was silencing the whole span — music and all — instead of removing just the spoken word. The scene preview now runs the real vocal-removal so you hear exactly what the clean copy will sound like: the word gone, the music and ambient playing through. (The whole-film continuous preview still hard-mutes those spans, since it can't separate audio on the fly.)

Use a second machine's GPU for the visual pass. You can now point the worker at more than one Ollama server, and a single film's frames are spread across all of them at once — so a second PC's graphics card roughly doubles the speed. Set it once on the worker with CLEANMEDIA_VLM_HOSTS (a comma-separated list of Ollama URLs), or pass --hosts to the analyze command. The pool balances itself: a faster card simply does more frames, and if one machine goes offline mid-run the pass keeps going on the others and picks up the rest on the next run.

Fixed a rare freeze in the multi-GPU visual pass. If a frame failed to extract or decode while analysis was spread across more than one graphics card, the pass could stop making progress and sit stuck instead of moving on. It now treats that frame as a skip (retried next run) and keeps going, so the pass can't stall.

One-command setup for a fresh machine. A new `scripts/install.sh` gets a new user from a downloaded copy of the project to a working worker in a single step — it installs everything the worker needs (uv and its private Python, FFmpeg, Ollama, and the vision model), only filling in what's missing and never touching what you already have, then prints the two remaining steps (install the plugin from the manifest URL, start the worker). It runs on macOS, Linux, and Windows (in Git Bash), and can point at an Ollama you already run elsewhere with `--ollama existing --ollama-host <url>`.

Easier multi-GPU setup. A new `scripts/vlm-hosts.sh` manages the pool of Ollama servers the visual pass fans across — `add`, `remove`, `set`, `clear`, and a `list` that probes every host and tells you which are ready (reachable and have the model). It saves the pool where the worker reads it on start, so you no longer hand-edit an environment variable.

Lighter "discreet" blur on the review page. Discreet mode now softens the picture less heavily, so you can still tell what's happening in a scene while you review and edit it, instead of it being blurred almost to nothing.

Queue page fits on one screen. On the queue tab, "Running now", "Up next", and "Recent" each scroll within their own area now, so all three stay visible at once instead of pushing each other down a long page — and the "Add to queue" collection list scrolls the same way. A busy queue no longer means scrolling the whole page to see what finished.

Pick exactly what to run, per film. Clicking a film in "Add to queue" now opens a dialog that shows what's already been done for it — which passes have finished, what's still running or queued, and how many findings are approved or waiting for review — and lets you tick the passes you want (profanity from subtitles, profanity from audio, the visual scene pass, and rendering a clean copy) and queue them all in one click. So "analyze for everything" is now a few checkboxes instead of adding each pass separately, and you won't accidentally re-queue something that's already done.

Sort the film list. The "Add to queue" film picker now has a sort control with the usual choices — name, release date (newest or oldest), recently added, community rating, and runtime — so a big library is easier to work through.

Analysis no longer fails on a brief network-drive hiccup. When your films live on a NAS or network share, a momentary dropped read used to fail a whole job — profanity analysis stopping with an "Invalid argument" error, or the visual pass refusing to run because shot detection only saw a fraction of the film. The worker now retries these reads a few times before giving up, so a passing glitch on the share no longer wastes a long run. A file that's genuinely unreadable still reports the same clear error, just after a couple of quick retries.


## 0.2.8.0 — 2026-08-15

Review library button + Studio review-page upgrades. The plugin page gains a '🎬 Review library' button that opens the worker's new library switcher — browse or search any film in any collection and open it for review, analyzed or not. Requires the matching worker update (restart the worker): the Studio review page now opens ANY video for hand review (scrub the whole film with audio, add cuts at the playhead) so analysis is an optional head-start, not a prerequisite; discreet mode now blurs the picture instead of hiding it, so you can play through a scene to find the edit without seeing the detail; and a top-left switcher (press /) jumps between films. Builds on 0.2.7.0.

## 0.2.7.0 — 2026-08-15

Flag from any device — new Remote tab. The plugin page gains a third tab, Remote, that lists what's playing on every client (including Roku and the mobile apps) with a 'Flag now' button and a 'Review' button for each. Flag captures a window at that device's current position as an unapproved finding, so you can mark a bad word or scene from your phone while it plays on the TV — no in-player button needed on native clients. Positions refresh a few times a second; the flag window and review retiming absorb the coarser reporting from set-top clients. Builds on 0.2.6.0.

## 0.2.6.0 — 2026-08-14

Confirm before removing a job. The X buttons in the queue (cancel a running pass, drop a queued job, remove a finished one) and 'Cancel all' now ask first, so a mis-click can't silently drop a job. The Remove dialog makes clear it only clears the list entry — the film's analysis and your review decisions are kept. Builds on 0.2.5.0's player buttons.

## 0.2.5.0 — 2026-08-14

Player buttons, hardened. Adds a second in-player button, 'Review this film', that opens the worker's review page for whatever is playing. The flag button's placement is now robust: it re-adds itself on a short interval and targets the main control bar, so it can no longer quietly vanish when Jellyfin re-renders the controls. Admin-only, browser (Jellyfin Web) only. Builds on 0.2.4.0's flag-a-moment button.

## 0.2.4.0 — 2026-08-14

Flag a moment during playback. A new flag button on the Jellyfin video player captures a short window around the current time (now +/- 1.5s, configurable) as an unapproved finding, so you can mark a bad word or scene while watching instead of hunting for it later in the review page. It appears in the review page as a manual finding to confirm, retime or classify — nothing acts during playback. Admin-only. The button is added by injecting a small script into the web client on startup; if the web directory is read-only the plugin log explains the one-line manual step. Also folds the old separate settings page into the tabbed Studio dashboard.

## 0.2.3.0 — 2026-08-10

Analysis schedule: restrict library analysis to chosen hours so it doesn't use the GPU while you're watching. A new Analysis schedule editor on the settings page sets a per-weekday allowed window (with a live allowed/paused status). The worker enforces it — queued passes wait for the window, and the long visual pass pauses at a checkpoint and resumes when it reopens; short profanity passes finish, and rendering is never delayed. Requires a worker restart to take effect. Builds on 0.2.2.0.

## 0.2.2.0 — 2026-08-10

Per-card Analyze and Cancel on the review grid: each film card now has its own button — Cancel while a pass is in flight (stops just that film's queued/running jobs), or Analyze otherwise. New one-click 'Analyze everything' (on the card and the film view) queues every engine a film still needs (profanity + visual) in one action, skipping anything already done or in flight. Builds on 0.2.1.3.

## 0.2.1.3 — 2026-08-10

Simpler film view: it's now a launcher — analyze, render a clean copy, or open the review page — with no per-finding list or player. All per-finding review (set mute/blur/skip, approve) happens on the worker review page, which gains a mute/blur/skip selector. Analyze is disabled unless an engine is ticked; clearer note that mutes/blurs need a render while skips work live.

## 0.2.1.2 — 2026-08-09

Film-view polish: an ETA next to each pass's percent; disable analysis engines already running/queued/done so you can't re-queue them; hide 'Next undecided' until there are findings and 'Add finding at playhead' unless the film can play; and a link to the worker's standalone review page. Builds on 0.2.1.1's live per-pass progress.

## 0.2.1.1 — 2026-08-09

Live analysis progress. The grid and film view now show each running pass with its own engine label and percent (a visual pass and a queued profanity pass no longer hide behind each other), with a progress bar; the film view shows progress on open without clicking Analyze. Builds on 0.2.1.0's 'Render clean copy' action.

## 0.2.1.0 — 2026-08-09

Render a clean copy from the film view. New 'Render clean copy' action applies approved mutes/blurs (and any approved skips) into a separate file via POST /api/render, reading the reviewed sidecar so only approved findings are acted on; the original is never modified. Live skips are unchanged.

## 0.2.0.5 — 2026-08-09

See the repository for changes.

## 0.2.0.4 — 2026-08-09

See the repository for changes.

## 0.2.0.3 — 2026-08-09

See the repository for changes.

## 0.2.0.2 — 2026-08-09

See the repository for changes.

## 0.2.0.1 — 2026-08-09

See the repository for changes.

## 0.2.0.0 — 2026-07-21

See the repository for changes.

## 0.1.0.2 — 2026-07-21

See the repository for changes.

## 0.1.0.1 — 2026-07-21

See the repository for changes.

## 0.1.0.0 — 2026-07-21

See the repository for changes.
