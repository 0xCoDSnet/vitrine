<p align="right">
  <a href="README.md">English</a>
</p>

<p align="center">
  <img src="data/icons/hicolor/scalable/apps/io.github._0xcodsnet.Vitrine.svg" width="96" height="96" alt="Иконка Vitrine">
</p>

<h1 align="center">Vitrine</h1>

<p align="center">
  Минималистичный менеджер библиотеки Windows-игр для Linux на базе Wine, DXVK, GTK4 и Libadwaita.
</p>

<p align="center">
  <a href="LICENSE"><img src="https://img.shields.io/badge/license-GPL--3.0--or--later-blue.svg" alt="Лицензия: GPL-3.0-or-later"></a>
  <img src="https://img.shields.io/badge/python-3.11%2B-3776ab.svg" alt="Python 3.11+">
  <img src="https://img.shields.io/badge/UI-GTK4%20%2B%20Libadwaita-4a86cf.svg" alt="GTK4 + Libadwaita">
</p>

---

## Зачем нужен Vitrine

Vitrine делает запуск и хранение Windows-игр в Linux простым и прозрачным:

- **Прозрачные префиксы**: один читаемый файл `games.json` и отдельный каталог `drive_c` на каждую игру. Симлинки Wine на домашние папки (`Documents`, `Desktop`, `Downloads` и т.д.) заменяются локальными каталогами внутри префикса.
- **Единый мастер установки**: откройте `.exe` или `.msi` командой `vitrine setup.exe`. Vitrine создаст 64-битный префикс, запустит установщик (при необходимости в виртуальном рабочем столе Wine), сравнит снимки файлов, разберёт ярлыки `.lnk`, извлечёт иконку из PE-файла и предложит основной исполняемый файл.
- **Настройки экрана и графики под рукой**: режим окна (`windowed`, `virtual_desktop`, `fullscreen`), разрешение, рендерер (`dxvk`, `opengl`, `wined3d`), VKD3D-Proton, драйвер (`xwayland` / `wayland`), VSync, DXVK HUD и ограничение FPS (`dxvk.maxFrameRate` / `d3d9.maxFrameRate` / `dxgi.maxFrameRate`) настраиваются для каждой игры отдельно.
- **Ноль pip-зависимостей в рантайме**: используется только стандартная библиотека Python 3.11+ и системные пакеты PyGObject (`GTK4` + `Libadwaita`).

Vitrine подойдёт тем, кому нужен лёгкий нативный лаунчер на GTK4 для автономных установщиков и сборок Windows-игр без громоздких клиентов и скрытых баз данных.

## Скриншоты

| Библиотека игр | Мастер установки | Менеджер рантаймов |
| :---: | :---: | :---: |
| ![Библиотека Vitrine](docs/screenshots/library.png) | ![Мастер установки Vitrine](docs/screenshots/installer.png) | ![Менеджер рантаймов Vitrine](docs/screenshots/runtimes.png) |

## Установка

### Нативные пакеты (`.rpm`, `.deb`, `.pkg.tar.zst`)

Скачайте пакет для вашего дистрибутива со страницы [GitHub Releases](https://github.com/0xCoDSnet/vitrine/releases):

- **Fedora / RHEL**:
  ```bash
  sudo dnf install ./vitrine-0.1.0-1.noarch.rpm
  ```
- **Debian / Ubuntu**:
  ```bash
  sudo apt install ./vitrine_0.1.0_all.deb
  ```
- **Arch Linux**:
  ```bash
  sudo pacman -U ./vitrine-0.1.0-1-any.pkg.tar.zst
  ```

### Пользовательская установка (без `sudo`)

Установите системные привязки GTK4 (если они ещё не установлены):

- Fedora: `sudo dnf install python3 python3-gobject gtk4 libadwaita`
- Ubuntu / Debian: `sudo apt install python3 python3-gi gir1.2-gtk-4.0 gir1.2-adw-1`
- Arch Linux: `sudo pacman -S python python-gobject gtk4 libadwaita`

Затем запустите установщик из архива `vitrine-0.1.0-linux-portable.tar.gz` или локального клона репозитория:

```bash
./packaging/install.sh
```

Скрипт установит код приложения в `~/.local/share/vitrine/app`, лаунчер `vitrine` в `~/.local/bin/vitrine`, а также `.desktop`-файл, SVG-иконку и AppStream-метаданные в `~/.local/share/`.

Удалить приложение без удаления префиксов игр и конфигурации:

```bash
./packaging/uninstall.sh
```

Для полного удаления пользовательских данных (префиксов, скачанных рантаймов, конфигов и логов) передайте флаг `--purge-data`.

### Запуск из исходников

```bash
git clone https://github.com/0xCoDSnet/vitrine.git
cd vitrine
PYTHONPATH=src /usr/bin/python3 -m vitrine --check-ui
PYTHONPATH=src /usr/bin/python3 -m vitrine
```

## Использование и CLI

```text
vitrine [ОПЦИИ] [КОМАНДА]
```

| Команда / Флаг | Назначение |
| :--- | :--- |
| `vitrine` | Открыть окно библиотеки GTK4 |
| `vitrine <file.exe\|msi>` | Открыть мастер установки для указанного `.exe` или `.msi` |
| `vitrine install <file> [ФЛАГИ]` | Запустить установку (`--headless`, `--name NAME`, `--id ID`, `--no-virtual-desktop`) |
| `vitrine run <game_id>` | Запустить игру по её идентификатору |
| `vitrine stop <game_id>` | Корректно остановить префикс игры (`wineserver -k` и резервные сигналы) |
| `vitrine list` | Вывести список игр и состояние их префиксов |
| `--root PATH` | Использовать портативный каталог (переопределяет `VITRINE_ROOT` и XDG) |
| `--check-ui` | Проверить доступность GTK4 и Libadwaita и выйти |
| `--version` | Вывести `vitrine 0.1.0` и выйти |

## Структура каталогов

По умолчанию Vitrine использует каталоги XDG Base Directory. Флаг `--root <dir>` или переменная окружения `VITRINE_ROOT=<dir>` переключает хранение в один портативный каталог.

| Назначение | Стандартный путь XDG | Портативный режим (`--root <dir>`) |
| :--- | :--- | :--- |
| Список игр | `~/.config/vitrine/games.json` | `<dir>/config/games.json` |
| Конфиги DXVK | `~/.config/vitrine/dxvk/<id>.conf` | `<dir>/config/dxvk/<id>.conf` |
| Префиксы Wine | `~/.local/share/vitrine/prefixes/<id>/` | `<dir>/prefixes/<id>/` |
| Рантаймы | `~/.local/share/vitrine/runtimes/{wine,dxvk,vkd3d}/` | `<dir>/runtimes/{wine,dxvk,vkd3d}/` |
| Извлечённые иконки | `~/.local/share/vitrine/icons/` | `<dir>/icons/` |
| Логи запуска | `~/.local/state/vitrine/logs/` | `<dir>/logs/` |
| Кэш загрузок | `~/.cache/vitrine/` | `<dir>/cache/` |

## План развития

- **v0.1** (текущая версия): встроенный менеджер `Kron4ek/Wine-Builds`, DXVK и VKD3D-Proton, системный Wine, мастер установки `.exe`/`.msi`, изолированные префиксы, настройки экрана и FPS, CLI, пакеты `.deb`/`.rpm`/`.pkg.tar.zst`.
- **v0.2** (в планах): бэкенд `umu-run` + GE-Proton (`UmuProtonRunner`), пакет Flatpak, интеграция с GameMode и контроллерами.

## Лицензия

Vitrine распространяется на условиях лицензии [GNU General Public License v3.0 or later](LICENSE).
