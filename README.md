<img src="data/icons/128.png" alt="" width="96">

# sim3tux

*Teaching a penguin to speak Simlish.*

sim3tux installs The Sims 3 and its packs on Linux from **your own disc images**,
one step at a time, and runs them with Proton. If your Sims still end up in a pool
without a ladder, that one is on you.

| Choose your discs | Watch them install |
|---|---|
| ![Choosing discs](data/screenshots/discs.png) | ![Installing](data/screenshots/installing.png) |
| **Add mods** | **Tune the graphics** |
| ![Recommended mods](data/screenshots/mods.png) | ![Graphics and performance](data/screenshots/graphics.png) |

## What it does

- Installs the base game, expansions and stuff packs from ISO files, in the right order
- Checks that each one really installed, and can undo or cancel a run
- Runs the 1.67 Super Patch, downloaded for you or from a file you already have
- Sets up umu-launcher and Proton if they are missing
- Helps you add recommended mods, such as those from NRaas
- Teaches the game about your graphics card, limits the frame rate, and can enlarge the
  interface for high-resolution screens
- Adds the game to Steam, Faugus, Lutris, the applications menu and the desktop
- Uninstalls everything it added, registry included

## How it works

1. **You choose** a Proton version, a folder and your ISO files. sim3tux looks inside each ISO
   to see which pack it is, so the file names don't matter.
2. **It sets up a private Windows environment** in that folder, using Proton through
   umu-launcher. The game, its registry, your mods and your saves all live there, so
   nothing is scattered around your system.
3. **It installs the discs in release order.** Each ISO is mounted, EA's own installer runs,
   and the ISO is unmounted again. You click through EA's installer; keep its default folder.
4. **It checks each step itself**, by looking at what was written, the registry and the game's
   version. If something didn't install, it says so and offers to try again.
5. **It runs EA's 1.67 Super Patch**, then adds your graphics card to the game's own list of
   cards. The original files are kept, so this can be undone.
6. **It adds your mods and shortcuts.** NRaas doesn't allow automatic downloads, so those open in
   your browser. sim3tux watches your Downloads folder and installs them as they arrive.

Shortcuts start the game directly instead of through EA's launcher, because the NoCD mod only
works that way.

If you cancel a first install, sim3tux deletes what it added. When you add packs later, it offers
to make a restore point first, so cancelling puts your game back as it was.

Once the game is installed, **Add packs** goes straight to the discs, with everything you already
have greyed out.

### Bigger menus and text

The Sims 3 draws its interface at a fixed size, so on a 1440p or 4K screen it is tiny. Under
**Graphics and performance**, pick an **Interface size** and press **Install**. sim3tux suggests a
size that suits your screen.

This uses the [Tiny UI Fix](https://modthesims.info/d/681624/tiny-ui-fix-for-the-sims-3.html) by
Just Harry. It is a script rather than a finished mod, so sim3tux does the fiddly part:

1. The first time, it downloads the script and what it needs (about 74 MB) into its own folder
   and checks each file. Nothing is installed system-wide.
2. The script reads the menus and text from your game, your packs and your mods, and makes one new
   mod file with bigger versions. Your game files are not changed.
3. sim3tux tells the game to load that file last, so it wins over the normal-sized menus.

Do this after adding your mods. The file is made to match them, so when your mods or packs change,
sim3tux shows an **Update** button. If making it fails or you cancel, the old one is put back, and
**Remove** takes it out completely.

## Install

Download the package for your system from the [releases page](https://github.com/detsibli/sim3tux/releases),
then run the matching command in the folder it is in.

| System | Command |
|---|---|
| Ubuntu 24.04+, Debian 13+, Linux Mint 22+, Pop!_OS 24.04+ | `sudo apt install ./sim3tux_*_all.deb` |
| Fedora, Nobara | `sudo dnf install ./sim3tux-*.fedora.noarch.rpm` |
| openSUSE Tumbleweed | `sudo zypper install --allow-unsigned-rpm ./sim3tux-*.opensuse.noarch.rpm` |
| Arch, Manjaro, EndeavourOS, CachyOS | `sudo pacman -U ./sim3tux-*-any.pkg.tar.zst` |

On Debian and Ubuntu, sim3tux can install missing 32-bit graphics libraries for you. On the
others it shows you the command.

## Good to know

- You need your own copy of the game. sim3tux does not include or download it.
- EA's download edition runs SecuROM activation every time it starts, before any mods load.
  sim3tux does not bypass it. The app tells you if your copy is that edition.
- Something went wrong? **Copy the log** on the first page puts the details on your clipboard.

## Build it yourself

```
python3 sim3tux.py     # run it from this folder
sh build.sh            # build the .deb into dist/
sh build.sh all        # build every package; needs nfpm
```

GitHub Actions builds all the packages on every push and installs each one on its distro.
To publish a release, change `VERSION` in `sim3tux.py`, then push a matching tag:

```
git tag v1.15.0
git push origin v1.15.0
```

## Credits

sim3tux is only the installer. The mods are the work of these people. It downloads them from
their own pages and does not include them.

| Mod | By |
|---|---|
| [NRaas](https://www.nraas.net/community) ErrorTrap, Overwatch, Traveler, NoCD, Register, Traffic, MasterController, GoHere and Consigner | Twallan, who created them; [Chain_Reaction](https://github.com/Chain-Reaction/NRaas), who maintains them; and the NRaas Industries community |
| [No Intro](https://modthesims.info/d/342922) | Rick |
| [No Build Sparkles](https://modthesims.info/d/343257) | HystericalParoxysm |
| [Tiny UI Fix](https://modthesims.info/d/681624/tiny-ui-fix-for-the-sims-3.html) | [Just Harry](https://github.com/just-harry/tiny-ui-fix-for-ts3) |
| [Sims 3 Settings Setter](https://github.com/sims3fiend/Sims3SettingsSetter) | sims3fiend, with work by [LazyDuchess](https://modthesims.info/d/658759/smooth-patch-2-1.html), Just Harry, [Arro](https://arro-now.tumblr.com) and thepancake1 |

Thanks also to [Mod The Sims](https://modthesims.info) for the mod framework, to NRaas Industries
for the graphics guides, and to the makers of
[umu-launcher](https://github.com/Open-Wine-Components/umu-launcher),
[Ultimate ASI Loader](https://github.com/ThirteenAG/Ultimate-ASI-Loader) (ThirteenAG),
[s3pi](https://sourceforge.net/projects/s3pi/) (Peter L Jones and Inge Jones),
[Mono.Cecil](https://github.com/jbevain/cecil) (Jb Evain) and
[PowerShell](https://github.com/PowerShell/PowerShell).

Made one of these and want the credit changed? Please open an issue.

The icon is [Sims 4 Flat-Modern-Minimalistic Icon](https://www.deviantart.com/smnmhmdy/art/Sims-4-Flat-Modern-Minimalistic-Icon-756268888)
by SmnMhmdy, used under [CC BY-SA 3.0](https://creativecommons.org/licenses/by-sa/3.0/).
Changes: resized, and the area around the circle made transparent.

## AI disclosure

sim3tux was made with a lot of help from AI.  I had Claude help me research and understand some things on how Proton handles installing games, etc. Especially with the 32bit installer/game this is.

Read the code before you trust it, as with any project, and please report anything that looks
wrong.

## Licence

Copyright (C) 2026 [detsibli](https://github.com/detsibli).
Free software under the [GNU GPL, version 3 or later](LICENSE). As an additional term under
section 7(b), modified versions must keep the credit to detsibli, with the link, in the
program's About page or other legal notices.

This is a fan project. It is not made or endorsed by Electronic Arts. The Sims is a trademark
of Electronic Arts.
