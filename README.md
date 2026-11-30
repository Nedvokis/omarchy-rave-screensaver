# Rave screensaver for Omarchy

A screensaver for [Omarchy](https://omarchy.org) that turns your screen into a rave:
ceiling lasers, haze, strobes, a spectrum ring in the centre and a crowd waving
penlights, all driven by the music that is playing on your computer.

![screenshot](docs/screenshot.jpg)

[Русская версия ниже](#по-русски)

## What it does

- Listens to the default audio output (whatever you are playing: Spotify, browser, mpv...).
- Finds the tempo of the track and makes the crowd jump, pump fists and wave penlights on the beat.
  Breaks, quiet intros and half-time parts do not throw the tempo off.
- The crowd reacts to loudness: with no music nobody dances, and when a track fades out
  people stop one by one.
- While music plays, the computer does not lock and the screen does not turn off.
  About 10 seconds after the music stops, the normal Omarchy lock timer runs again.
- Any key, mouse move or focus change closes it, like the stock screensaver.

## Requirements

- Omarchy (Hyprland with the Lua config).
- **kitty** as the default terminal. The picture is drawn with the kitty graphics protocol.
  In any other terminal Omarchy keeps showing its stock screensaver.
- `python3` and `parec` (from `libpulse`). Both are present on a standard Omarchy install.

## Install

```bash
git clone https://github.com/Nedvokis/omarchy-rave-screensaver.git
cd omarchy-rave-screensaver
./install.sh
```

The script:

1. copies the program to `~/.local/share/rave-screensaver`;
2. creates a Python environment there with `numpy`;
3. adds a short block to `~/.config/hypr/autostart.lua` that puts its
   `omarchy-screensaver` in front of the stock one in `PATH`
   (nothing in `/usr/share/omarchy` is changed);
4. reloads Hyprland.

Try it right away:

```bash
omarchy-launch-screensaver force
```

Then play some music. Apps that were already open keep the old `PATH`, so if the idle
screensaver still shows the stock picture, log out and back in once.

## Settings

Environment variables, set them for example in the same `autostart.lua` block with `hl.env`:

| Variable | Default | Meaning |
|---|---|---|
| `RAVE_STROBE` | `1` | `0` turns off strobe flashes |
| `RAVE_WIDTH` | `640` | internal render width; lower it on a slow machine |
| `RAVE_FPS` | `60` | target frame rate |

To go back to the stock screensaver without uninstalling:

```bash
mkdir -p ~/.config/rave-screensaver && touch ~/.config/rave-screensaver/off
```

Delete that file to turn the rave back on.

## Uninstall

```bash
./uninstall.sh
```

It puts everything back the way it was before `install.sh`:

- removes `~/.local/share/rave-screensaver`;
- removes only its own block from `autostart.lua`, so the file is byte for byte what you had
  (and if `install.sh` created the file, it is deleted);
- turns "stay awake" back off if the screensaver was holding it for music.

Omarchy's own screensaver files are never touched, so the stock screensaver (including a custom
`~/.config/omarchy/branding/screensaver.txt`) works again right away.
A copy of your `autostart.lua` from before the install is kept in
`~/.local/share/rave-screensaver/autostart.lua.before-rave` until you uninstall.

---

## По-русски

Заставка для Omarchy: лазеры, дым, стробоскоп, кольцо спектра в центре и толпа
со светящимися палочками. Всё движется под музыку, которая играет на компьютере.

**Что умеет**

- Слушает звук, который идёт на выход по умолчанию: любой плеер, браузер, Spotify.
- Определяет темп трека, толпа прыгает и машет в такт. Проигрыши, тихие вступления
  и куски в половинном ритме темп не сбивают.
- Без музыки толпа стоит. Когда трек затухает, люди перестают танцевать по одному.
- Пока играет музыка, компьютер не блокируется и экран не гаснет. Примерно через 10 секунд
  после того, как музыка стихла, снова идёт обычный отсчёт до блокировки.
- Закрывается любой клавишей или движением мыши, как обычная заставка.

**Что нужно**

- Omarchy.
- Терминал по умолчанию — **kitty**. В другом терминале останется стандартная заставка.
- `python3` и `parec` (пакет `libpulse`), в Omarchy они уже есть.

**Установка**

```bash
git clone https://github.com/Nedvokis/omarchy-rave-screensaver.git
cd omarchy-rave-screensaver
./install.sh
```

Скрипт копирует программу в `~/.local/share/rave-screensaver`, ставит туда `numpy`,
добавляет короткий блок в `~/.config/hypr/autostart.lua` и перезагружает настройки Hyprland.
Файлы Omarchy в `/usr/share/omarchy` не меняются.

Проверить сразу: `omarchy-launch-screensaver force` и включить музыку.
Если по таймеру всё ещё показывается стандартная заставка, выйди из сеанса и зайди снова.

**Настройки**: переменные `RAVE_STROBE=0` (без стробоскопа), `RAVE_WIDTH` (ниже — быстрее
на слабом компьютере), `RAVE_FPS`. Временно вернуть стандартную заставку:
`touch ~/.config/rave-screensaver/off`, удалить файл — вернуть рейв.

**Удаление**: `./uninstall.sh`. Возвращает всё как было до установки: удаляет программу,
убирает из `autostart.lua` только свой блок (файл становится точно таким, как был;
если его создал `install.sh`, файл удаляется) и выключает режим «не засыпать», если заставка
его держала. Файлы стандартной заставки Omarchy не трогаются, поэтому она сразу работает как раньше,
включая свой текст в `~/.config/omarchy/branding/screensaver.txt`.

## License

MIT
