# dsort

A Linux file sorter for download folders. Run it once to tidy existing files or
watch for completed writes and incoming renames using inotify. Only regular
files directly inside a watched folder are sorted. Subdirectories and symlinks
are skipped.

## Install

Requires Python 3.11+ and Linux with glibc 2.28+ and renameat2 support.
No pip packages are required.

```sh
git clone --branch rewrite/linux-sorter https://github.com/XharityS/dsort.git
cd dsort
make
make test
make install
```

The executable goes in ~/.local/bin. The sample config is installed only if
absent, under $XDG_CONFIG_HOME/dsort/config.toml (default ~/.config/dsort/config.toml).
Edit the watch list to match your existing folders before starting.
Use `./dsort` directly after `make` or add ~/.local/bin to PATH after installation.

## Use

```sh
dsort --scan --dry-run          # preview existing files
dsort -s                       # move existing files once
dsort                          # monitor new arrivals in the foreground
dsort -d                       # detach after watches are installed
dsort -c ./custom.toml -sn      # preview using a different config
```

With the default zero delay, monitoring starts with future events. Run a scan separately for older files.
Dry runs preview each move against the current filesystem. They leave files
and destination directories untouched.

The detached daemon keeps its PID and rotating log in a private dsort directory
under $XDG_RUNTIME_DIR (fallback ~/.local/state/dsort). Only one detached daemon
can use that directory at a time.

```sh
pidfile="${XDG_RUNTIME_DIR:-$HOME/.local/state}/dsort/dsort.pid"
kill -HUP "$(cat "$pidfile")"   # reload config and watches
kill -TERM "$(cat "$pidfile")"  # stop
```

Invalid reloads are logged and the running configuration stays active. A lost
watch (for example, renaming an input directory) stops the watcher with an error.
An inotify queue overflow triggers a scan.

## Optional sorting delay

Set `delay_seconds = 1800` above `[rules]` to keep files in place for 30 minutes.
Zero or an omitted setting enables immediate sorting. Each completed write or
incoming rename starts a fresh timer. Monitoring wakes up when the next file
is due, even if no further files arrive. Reloading recalculates pending timers.

With a positive delay, the watcher also checks existing files at startup.
For existing files and one-shot scans, age is estimated from Linux inode change
time (including renames and metadata changes). A scan skips files still inside
the grace period and exits immediately. Dry runs use the same timing rules.

### Per-rule delays

A string destination inherits the global delay. An inline table sets the delay
for that pattern, including zero for immediate sorting. The first matching rule
supplies both the destination and the delay. An exact filename works too.

```toml
watch = ["~/Downloads"]
delay_seconds = 1800
default = { target = "Unsorted", delay_seconds = 7200 }

[rules]
"*wallhaven*" = { target = "~/.wallpapers/wallhaven", delay_seconds = 0 }
"*.zip" = { target = "Archives", delay_seconds = 86400 }
"*.pdf" = "Documents"
```

When only individual rules enable delays, startup checks existing files covered
by those delays. Immediate rules still monitor future arrivals. A manual scan
applies each file's own delay.

## Configuration

```toml
watch = ["~/Downloads", "~/Desktop"]
default = "Other"
collision = "rename"
ignore = ["*.part", "*.crdownload", "*.download"]
log_level = "normal"

[rules]
"*wallhaven*" = "~/.wallpapers"
"*.pdf" = "Documents"
"*.zip" = "/mnt/storage/Archives"
"*.png" = "Images"
```

Patterns are case-sensitive shell globs matched against the filename. Ignore
patterns are checked first, then the first matching rule wins. Unmatched files
use the default destination (Other if omitted). Set the default or a rule's
destination to an empty string to leave matching files in place.

Relative destinations are resolved inside the source's watched folder. Absolute
paths and ~ are supported. Relative watch paths are relative to the startup
working directory. A destination pointing at another watched root is rejected
to prevent routing loops. The prefix .dsort-stage- is reserved for temporary copies.

Collision modes are rename (file.jpg becomes file(1).jpg), skip (retain both
files), and overwrite (explicitly replace the destination). Cross-filesystem moves
copy to a temporary file in the destination directory and publish the completed
copy before removing the source. Log levels are quiet, normal, and verbose.

`make uninstall` removes the installed executable and preserves the config.
