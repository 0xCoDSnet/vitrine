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
  <a href="https://github.com/0xCoDSnet/vitrine/actions/workflows/ci.yml"><img src="https://github.com/0xCoDSnet/vitrine/actions/workflows/ci.yml/badge.svg" alt="CI"></a>
  <img src="https://img.shields.io/badge/python-3.11%2B-3776ab.svg" alt="Python 3.11+">
  <img src="https://img.shields.io/badge/UI-GTK4%20%2B%20Libadwaita-4a86cf.svg" alt="GTK4 + Libadwaita">
</p>

---

## Зачем нужен Vitrine

Vitrine делает запуск и хранение Windows-игр в Linux простым и прозрачным:

- **Интерфейс по GNOME HIG**: единая навигация между разделами **Библиотека**, **Виртуальная LAN** и **Рантаймы** (`Adw.ViewSwitcher`) с адаптивной нижней панелью, переключателем оформления (**Системная / Светлая / Тёмная**) и горячими клавишами (`Ctrl+I`, `Ctrl+N`, `Ctrl+F`, `Ctrl+1/2/3`, `Ctrl+,`, `Ctrl+?` / `F1`).
- **Удобная библиотека игр**: переключение между **Плиткой** и **Списком**, запуск и остановка в 1 клик, **Избранное**, фильтрация («Все игры», «Избранное», «Запущенные»), сортировка («По названию», «Недавно запущенные»), заметки к играм, учёт времени последнего запуска и установка перетаскиванием (drag-and-drop) файлов `.exe` / `.msi`.
- **Прозрачные префиксы**: один читаемый файл `games.json` и отдельный каталог `drive_c` на каждую игру. Симлинки Wine на домашние папки (`Documents`, `Desktop`, `Downloads` и т.д.) заменяются локальными каталогами внутри префикса.
- **Единый мастер установки**: откройте `.exe` или `.msi` командой `vitrine setup.exe` (или перетащите файл в окно библиотеки). Vitrine создаст 64-битный префикс, запустит установщик (при необходимости в виртуальном рабочем столе Wine), сравнит снимки файлов, разберёт ярлыки `.lnk`, извлечёт иконку из PE-файла и предложит основной исполняемый файл.
- **Настройки экрана и графики под рукой**: режим окна (`windowed`, `virtual_desktop`, `fullscreen`), разрешение, рендерер (`dxvk`, `opengl`, `wined3d`), VKD3D-Proton, драйвер (`xwayland` / `wayland`), VSync, DXVK HUD и ограничение FPS (`dxvk.maxFrameRate` / `d3d9.maxFrameRate` / `dxgi.maxFrameRate`) настраиваются для каждой игры отдельно.
- **Автонастройка в 1 клик и автообновления**: кнопка **Настроить автоматически** сама скачивает и подключает Wine + DXVK. Vitrine автоматически проверяет релизы на GitHub, обновляет неактивные рантаймы и обновляет пользовательскую установку в 1 клик с fail-closed проверкой SHA-256, AST-валидацией Python и атомарным откатом.
- **Встроенная P2P Virtual LAN (EasyTier)**: совместная игра по зашифрованной виртуальной локальной сети (`100.120.x.0/24`). EasyTier скачивается автоматически при первом запуске, режим **Авто** сам выбирает прямой P2P или E2EE-ретранслятор (ручные режимы *Friend-Host*, *Свой VPS* и *Запасной узел* скрыты в «Дополнительных настройках»), раздел **Мои комнаты** позволяет переключаться между сохранёнными комнатами в 1 клик (1 активная комната за раз), а кнопка `CAP_NET_ADMIN` в 1 клик убирает запросы пароля. Есть экспорт `.toml` для друзей на Windows (EasyTier GUI).
- **Ноль pip-зависимостей в рантайме**: используется только стандартная библиотека Python 3.11+ и системные пакеты PyGObject (`GTK4` + `Libadwaita`).

Vitrine подойдёт тем, кому нужен лёгкий нативный лаунчер на GTK4 для автономных установщиков и сборок Windows-игр без громоздких клиентов и скрытых баз данных.

## Скриншоты

<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="docs/screenshots/library-dark.png">
    <source media="(prefers-color-scheme: light)" srcset="docs/screenshots/library.png">
    <img alt="Библиотека Vitrine" src="docs/screenshots/library.png">
  </picture>
</p>

| Карточка игры | Виртуальная LAN |
| :---: | :---: |
| ![Карточка игры в Vitrine](docs/screenshots/game-detail.png) | ![Виртуальная LAN в Vitrine](docs/screenshots/lan.png) |
| **Менеджер рантаймов** | **Мастер установки** |
| ![Менеджер рантаймов Vitrine](docs/screenshots/runtimes.png) | ![Мастер установки Vitrine](docs/screenshots/installer.png) |

## Установка

### Нативные пакеты (`.rpm`, `.deb`, `.pkg.tar.zst`)

Скачайте пакет для вашего дистрибутива со страницы [GitHub Releases](https://github.com/0xCoDSnet/vitrine/releases):

- **Fedora / RHEL**:
  ```bash
  sudo dnf install ./vitrine-0.3.0-1.noarch.rpm
  ```
- **Debian / Ubuntu**:
  ```bash
  sudo apt install ./vitrine_0.3.0_all.deb
  ```
- **Arch Linux**:
  ```bash
  sudo pacman -U ./vitrine-0.3.0-1-any.pkg.tar.zst
  ```

### Пользовательская установка (без `sudo`)

Установите системные привязки GTK4 (если они ещё не установлены):

- Fedora: `sudo dnf install python3 python3-gobject gtk4 libadwaita`
- Ubuntu / Debian: `sudo apt install python3 python3-gi gir1.2-gtk-4.0 gir1.2-adw-1`
- Arch Linux: `sudo pacman -S python python-gobject gtk4 libadwaita`

Затем запустите установщик из архива `vitrine-0.3.0-linux-portable.tar.gz` или локального клона репозитория:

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
| `vitrine lan install [--tag TAG]` | Скачать, проверить SHA-256 и установить EasyTier |
| `vitrine lan create [ФЛАГИ]` | Создать LAN-комнату (`--mode auto\|friend_host\|custom_relay\|community_relay`, `--auto-install`, `--relay URI`, `--no-public-relay`, `--name`, `--export-toml PATH`, `--no-save`) |
| `vitrine lan join <invite_uri> \| --invite-file PATH` | Подключиться к комнате по коду `vitrine-lan://v1/...` (или из файла / `-` stdin; сохраняется автоматически без `--no-save`) |
| `vitrine lan rooms [--json]` | Список сохранённых LAN-комнат (`lan_rooms.json`) |
| `vitrine lan connect <room_id> [--auto-install]` | Подключиться или переключиться на сохранённую LAN-комнату (fail-closed остановка текущей) |
| `vitrine lan forget <room_id>` | Удалить сохранённую LAN-комнату |
| `vitrine lan export-toml <uri> \| --invite-file PATH [-o PATH]` | Экспортировать `.toml`-конфиг для Windows (EasyTier GUI) |
| `vitrine lan status [--json]` | Показать текущий виртуальный IP, тип маршрута (`Local`/`P2P`/`Relay`) и пинг пиров |
| `vitrine lan stop` | Остановить LAN-сессию и удалить временные конфиги `0600` |
| `vitrine update [--check\|--apply] [--runtimes-only] [--json]` | Проверить или применить обновления Vitrine и рантаймов (SHA-256 + атомарный откат) |
| `--root PATH` | Использовать портативный каталог (переопределяет `VITRINE_ROOT` и XDG) |
| `--check-ui` | Проверить доступность GTK4 и Libadwaita и выйти |
| `--version` | Вывести `vitrine 0.3.0` и выйти |

## Автообновления и автонастройка в 1 клик

- **Автонастройка Wine + DXVK**: если Wine не найден, баннер предлагает кнопку **Настроить автоматически**, которая в один клик скачивает и активирует свежие сборки Wine-Staging и DXVK.
- **Автоматические обновления приложения и рантаймов**: включены по умолчанию в **Настройки → Обновления** (или через CLI `vitrine update --apply`).
  - **Пользовательская установка** (`./packaging/install.sh`): обновление скачивается с fail-closed проверкой SHA-256, проверяет синтаксис всех `.py`-файлов и `__version__` через AST, атомарно подменяет файлы с полным откатом при ошибке и предлагает кнопку **Перезапустить Vitrine** (безопасно отменяя перезапуск, если не удалось остановить привилегированный процесс LAN).
  - **Системные пакеты** (`.deb`/`.rpm`/`.pkg.tar.zst`): скачивает и проверяет SHA-256 подходящего пакета и копирует команду установки (`sudo dnf/apt/pacman ...`) в буфер обмена.
  - **Рантаймы в фоне**: установленные Wine, DXVK, VKD3D-Proton и EasyTier обновляются автоматически только когда они не заняты запущенной игрой или активной LAN-сессией.

## P2P Virtual LAN (EasyTier)

Откройте вкладку **Виртуальная LAN** в переключателе заголовка окна (или нажмите `Ctrl+2`, либо используйте `vitrine lan ...`), чтобы играть с друзьями по локальной сети:

- **Режим «Авто» без лишних барьеров**: EasyTier скачивается автоматически при первом создании или входе в комнату. Режим **Авто** по умолчанию проверяет IPv6/STUN/UPnP и выбирает прямой P2P (*Friend-Host*) при доступности, ваш сохранённый ретранслятор либо автоматически подбирает самый быстрый живой публичный E2EE-узел сообщества за NAT/CGNAT (с анти-SSRF пиннингом публичных IP; отключается флагом `--no-public-relay` в CLI). Ручной выбор режима (*Friend-Host*, *Свой VPS / узел*, *Узел сообщества*), порт и диагностика сети скрыты в свёрнутом разделе **Дополнительные настройки**.
- **Мои комнаты (переключение в 1 клик)**: созданные и добавленные комнаты сохраняются в файле `lan_rooms.json` с правами `0600`. Переключайтесь между комнатами одним нажатием (одновременно активна только одна комната, чтобы не ломать UDP broadcast в Wine), копируйте коды приглашений, сохраняйте `.toml` для Windows или удаляйте комнаты.
- **Друзья на Windows**: нажмите **Сохранить .toml для Windows (EasyTier GUI)** (или выполните `vitrine lan export-toml`) и передайте файл — на Windows достаточно открыть EasyTier GUI → Import Config → Start и подключиться к виртуальному IP хоста в игре.
- **Модель безопасности**: архивы EasyTier проходят обязательную fail-closed проверку SHA-256. Конфигурации комнат записываются атомарно с правами `0600` в каталог `0700`, секрет сети не передаётся в аргументах процесса, а временные файлы удаляются при остановке. Кнопка **Включить запуск без пароля (1 клик)** в диалоге LAN или Менеджере рантаймов один раз выдаёт `CAP_NET_ADMIN` через `pkexec setcap` (с резервным запуском через `pkexec`).

## Структура каталогов

По умолчанию Vitrine использует каталоги XDG Base Directory. Флаг `--root <dir>` или переменная окружения `VITRINE_ROOT=<dir>` переключает хранение в один портативный каталог.

| Назначение | Стандартный путь XDG | Портативный режим (`--root <dir>`) |
| :--- | :--- | :--- |
| Список игр | `~/.config/vitrine/games.json` | `<dir>/config/games.json` |
| Сохранённые LAN-комнаты (`0600`) | `~/.config/vitrine/lan_rooms.json` | `<dir>/config/lan_rooms.json` |
| Конфиги DXVK | `~/.config/vitrine/dxvk/<id>.conf` | `<dir>/config/dxvk/<id>.conf` |
| Префиксы Wine | `~/.local/share/vitrine/prefixes/<id>/` | `<dir>/prefixes/<id>/` |
| Рантаймы | `~/.local/share/vitrine/runtimes/{wine,dxvk,vkd3d,easytier}/` | `<dir>/runtimes/{wine,dxvk,vkd3d,easytier}/` |
| Извлечённые иконки | `~/.local/share/vitrine/icons/` | `<dir>/icons/` |
| Логи запуска | `~/.local/state/vitrine/logs/` | `<dir>/logs/` |
| Кэш загрузок | `~/.cache/vitrine/` | `<dir>/cache/` |

## План развития

- **v0.1**: встроенный менеджер `Kron4ek/Wine-Builds`, DXVK и VKD3D-Proton, системный Wine, мастер установки `.exe`/`.msi`, изолированные префиксы, настройки экрана и FPS, CLI, пакеты `.deb`/`.rpm`/`.pkg.tar.zst`.
- **v0.2**: P2P Virtual LAN на базе EasyTier (сохранённые комнаты, режим «Авто», экспорт `.toml` для Windows, `CAP_NET_ADMIN` в 1 клик), безопасные автообновления (fail-closed SHA-256 и атомарный откат), автонастройка Wine + DXVK в 1 клик и усиление безопасности менеджера рантаймов.
- **v0.3** (текущая версия): редизайн интерфейса по GNOME HIG (единая навигация Библиотека / Виртуальная LAN / Рантаймы на `Adw.ViewStack`, режимы Плитка/Список, избранное и фильтры, заметки к играм, светлая и тёмная темы, горячие клавиши и подготовка к open-source публикации).
- **v0.4** (в планах): бэкенд `umu-run` + GE-Proton (`UmuProtonRunner`), пакет Flatpak, интеграция с GameMode и контроллерами.

## Безопасность и участие в разработке

- **Безопасность**: модель безопасности, границы доверия и порядок приватного сообщения об уязвимостях описаны в [SECURITY.md](SECURITY.md).
- **Разработка**: инструкции по настройке окружения, запуску тестов и архитектурные правила собраны в [CONTRIBUTING.md](CONTRIBUTING.md).

## Лицензия

Vitrine распространяется на условиях лицензии [GNU General Public License v3.0 or later](LICENSE).
