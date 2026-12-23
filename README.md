<p align="center"><img src="docs/images/banner.png" alt="Linux Drive Cleanup. See what fills your drive. Clean it with clicks." width="100%"></p>

<p align="center">
  <img alt="Ubuntu, Debian, Fedora, Arch and openSUSE" src="https://img.shields.io/badge/Ubuntu%20%7C%20Debian%20%7C%20Fedora%20%7C%20Arch%20%7C%20openSUSE-1240e0?logo=linux&logoColor=white">
  <img alt="Python 3.8 or newer" src="https://img.shields.io/badge/Python-3.8%2B-1240e0?logo=python&logoColor=white">
  <img alt="No packages to install" src="https://img.shields.io/badge/packages%20to%20install-none-1240e0">
  <a href="LICENSE"><img alt="MIT license" src="https://img.shields.io/badge/license-MIT-1240e0"></a>
</p>

Linux Drive Cleanup is a small app that runs on your own computer and opens in your browser. It finds what fills your drive, and you clean it with clicks instead of commands. It works on Ubuntu, Debian, Mint, Fedora, RHEL, Arch, Manjaro and openSUSE.

![The app listing the whole drive, cleaning caches, moving a file to the Trash and back, and removing two programs](docs/images/demo.gif)

<p align="center"><sub>All pictures here show a sample PC.</sub></p>

## Get started

1. Paste this in a terminal, as your normal user and without `sudo`:

   ```bash
   curl -fLO https://raw.githubusercontent.com/ASIFXS/free-space-increaser/main/linux-drive-cleanup.py
   python3 linux-drive-cleanup.py
   ```

   No `curl`? Open [`linux-drive-cleanup.py`](linux-drive-cleanup.py), press the download button, and run it with `python3`.

2. Your browser opens the app. Press **Add to app menu**, and from then on you open it like any other program.

There is nothing else to install. To stop the app, press Ctrl+C in the terminal. It also stops by itself 15 minutes after you close the page.

## Which Linux?

![Ubuntu, Debian and Mint use apt; Fedora and RHEL use dnf; Arch and Manjaro use pacman; openSUSE uses zypper](docs/images/systems.png)

The app finds out which Linux you have. You can also choose it yourself in **Settings**. On any other Linux it still cleans caches and files and removes snap and Flatpak apps, and it leaves system packages alone.

## What you can do

### See everything on your drive

![The Everything tab, which splits the whole drive into what you can delete, clean or remove, and what is locked](docs/images/everything.png)

**Everything** accounts for all the used space, in five groups:

| Group | What is in it |
|---|---|
| **You can delete** | Your files, folders and app data. They go to the Trash, and **Undo** brings them back |
| **You can clean** | Caches, logs and leftovers |
| **You can remove** | Programs, Docker images, containers and volumes, and software installed by hand in `/opt` and `/usr/local`. These can't go to the Trash, so you're always asked first |
| **Locked** | What Linux and your apps need. No delete button, but you can open it and look |
| **Not readable yet** | Folders Linux hides from normal users. **Look inside** asks for your password and only reads sizes |

Click any folder to see what is inside and how big each part is, down to the smallest file. Every item shows its full location. Press **Show in Files** and your file manager opens with that exact file or folder selected.

### Clean caches and logs in one click

![The Clean up tab, with one button that cleans everything ticked](docs/images/clean-up.png)

**Safe to clean** covers browser caches, downloaded package files, old system logs, old snap versions, pip and npm downloads, thumbnails, ROS logs and crash reports. One button cleans every ticked item.

**Your choice** covers things you may still want: the Trash, unused packages and old kernels, Docker images and build cache, Conda downloads, Flatpak runtimes, AI models, ROS build files and Gazebo models. Each has a note and its own button. On Arch and Manjaro, the files left by `yay` and `paru` are in the safe list too.

### Find your biggest and oldest files

![The My files tab, with a map of the home folder by size](docs/images/files.png)

The map shows your home folder by size. Press a folder to look inside. The list below it has your 3,000 largest files, which you can filter by type or by how long ago you opened them. Files you delete go to the Trash, and **Undo** puts them back.

### Remove programs you don't use

![The Programs tab, listing programs not used in 3 months](docs/images/programs.png)

See every system, snap and Flatpak package, with the programs you haven't used in 3 months listed first. You can also filter by what you used in the last month, 3 months or year, or not for over a year. Packages that Linux needs are locked.

![The confirmation window lists everything that will be removed](docs/images/confirm.png)

### Watch each command as it runs

The Terminal panel at the bottom shows the commands and their output live.

### Set it up your way

![The Settings window](docs/images/settings.png)

Choose your Linux, when a file counts as old, when a program counts as unused, how much of the system logs to keep, and light or dark colors. The app remembers this, and which items you unticked, in `~/.config/linux-drive-cleanup/settings.json`.

![The My files tab in dark mode](docs/images/dark.png)

## How it works

![The page in your browser talks to the Python app on your PC, which works on your files, package tools and the system password window](docs/images/how-it-works.png)

## Is it safe?

![Clean up deletes caches, My files uses the Trash, Programs uninstalls](docs/images/what-happens.png)

![A trial run stops the removal if Linux needs any part of it](docs/images/remove-program.png)

- **It stays on your computer.** The app sends nothing to the internet and loads nothing from it.
- **Other websites can't use it.** It accepts connections only from your own computer, and only with the one-time key in the link it opens.
- **It never sees your password.** Steps that need administrator rights go through your system's own password window (`pkexec`).
- **It skips open programs.** A browser's cache is left alone while that browser is running.
- **It doesn't follow links out of your home folder** when it deletes, and it won't touch a folder that has another drive connected inside it.

You can read everything it does in [`src/app.py`](src/app.py).

## Good to know

- **"Last used" is a best guess.** It comes from when Linux last read a file, and background tools can change that. Some drives don't record it (`noatime`), and the app tells you if yours is one of them. Snap and Flatpak apps have no usage date.
- **Moving files to the Trash doesn't free space** until you empty it.
- **What has been tested:**

  | | How |
  |---|---|
  | Whole-drive list, **Show in Files**, caches, Trash, Undo, cleaning Docker images, `apt` | On Ubuntu 24.04 |
  | Deleting single Docker items, by-hand software and folders owned by the administrator | The checks and the exact commands, but not yet the deletion itself |
  | `dnf` 4, `pacman`, `zypper` | With the real tools and small test packages, not on a full Fedora, Arch or openSUSE computer |
  | `dnf` 5, snap, Flatpak, Conda, the system password window | Not yet |

  If something goes wrong, please open an issue and say which Linux you use.

## Work on the code

| Path | What it is |
|---|---|
| `linux-drive-cleanup.py` | The finished app, in one file. It's built, so don't edit it by hand |
| `src/app.py` | The part that measures and cleans |
| `src/ui.html` | The page you see |
| `demo/` | The sample PC and download section for the demo page |
| `docs/` | The demo page, pictures and drawings |
| `tests/` | Tests that use a temporary home folder |
| `build.py` | Puts `src/` and `demo/` together |

```bash
python3 build.py                  # after you change src/ or demo/
python3 tests/test_app.py         # needs no admin rights and leaves your files alone
```

To try the page without cleaning anything, open the demo:

```bash
python3 -m http.server 8000 --directory docs    # then open http://localhost:8000
```

## License

[MIT](LICENSE). You can use, change and share it.

## Author

Made by **ASIFXS**

GitHub: [@ASIFXS](https://github.com/ASIFXS)<br>
Email: [mguasifali@gmail.com](mailto:mguasifali@gmail.com)
