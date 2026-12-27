# Эксплуатация: текущее состояние и runbook

Снапшот на 2026-07-14. Система развёрнута и работает в режиме БЕЗ моста.

## Адреса и доступы

| Что | Где | Доступ |
|---|---|---|
| MikroTik hAP ac2 | 192.168.88.1 | ssh/winbox `admin` (пароль у владельца); API-юзер `homesec` только с Pi |
| Raspberry Pi 3B | 192.168.88.2 | `ssh znz@192.168.88.2` |
| Панель HomeSec | http://192.168.88.2:8000 | `admin` / см. `.env` |
| AdGuard Home | http://192.168.88.2:3000 | `admin` / см. `.env` |
| Секреты | `/opt/homesec/backend/.env` на Pi | chmod 600, в гите нет |
| WAN | ether1 ← DHCP от Huawei (192.168.0.1) | двойной NAT, это осознанно |

Wi-Fi MikroTik: **Cherkash-5G** (5ГГц, канал 36, основная), **Podliva**
(2.4ГГц = радио wlan1, ГОСТЕВАЯ: порт в bridge-guest, сеть 192.168.90.0/24,
изоляция, 20 Мбит/с). Семейный 2.4ГГц — на Archer C6 (режим AP).

**Камера в подъезде живёт в гостевой сети** (с 2026-12-27), чтобы дешёвое устройство
с закрытой прошивкой не видело домашние. На роутере для этого три вещи:

- порт `ether3` (на нём только камера) состоит в `bridge-guest`, а не в `bridge`;
- закреплённый адрес `192.168.90.5` в `guest-dhcp` с комментарием `hs: IP_camera`
  (вне пула `guest-pool`; в самой камере включён DHCP);
- правило `hs: camera answers home devices` перед `hs: guest isolation`: камера
  отвечает на соединения из домашней сети, но сама начать их не может.

```routeros
/ip firewall filter add chain=forward action=accept src-address=192.168.90.5 \
    dst-address=192.168.88.0/24 connection-state=established,related \
    comment="hs: camera answers home devices" place-before=[find comment="hs: guest isolation"]
```

HomeSec находит камеру по аренде DHCP и следит за ней как раньше. Home Assistant
ходит к ней по новому адресу. Откат: вернуть `ether3` в `bridge`, убрать аренду и
правило; камера получит адрес из домашней сети, его нужно заново указать в Home Assistant.

## Кто в сети дома и список устройств на пульте (с 2026-12-27)

`sensor.homesec_household` — число членов семьи, у которых сейчас в домашней сети есть своё
устройство. В атрибуте `groups` — все устройства по владельцам: взрослые, дети, гости с
устройствами, затем «Общие», «Умный дом и сеть», «Без владельца». По каждому устройству только
имя, в сети ли оно и когда было в последний раз; адресов и MAC там нет. Это показывает, что
устройство дома, а не что дома человек: телефоны детей почти не подключаются к домашнему Wi-Fi.

## Действия с настенного пульта (с 2026-12-27)

Пульт на стене (панель Луны в Home Assistant) показывает интернет детей и теперь может
менять его: пауза (15, 30, 60, 120 минут или до утра), снять паузу, добавить время
(15, 30, 60 минут). Решает по-прежнему только Pi.

- **Код родителей.** Задаётся в боте кнопками: «⏸ Пауза» → «🔢 Код для пульта», 4 цифры,
  вводится дважды. В базе лежит не код, а его ключ (`panel_code_key`). Без кода пульт
  ничего изменить не может. Задать и убрать код могут оба родителя.
- **Как идёт команда.** Панель публикует её в брокер Home Assistant (`mqtt.publish`,
  тема `homesec/panel/command`), бэкенд на Pi слушает эту тему. Код по сети не идёт:
  панель шлёт SHA-256 от ключа кода, одноразового значения от Pi и самой команды.
  Одноразовое значение меняется после каждой попытки, поэтому записанную команду нельзя
  ни повторить, ни переделать в другую. Ответ и новое значение Pi публикует сразу:
  `sensor.homesec_panel_reply` и `sensor.homesec_panel_control`.
- **Защита.** Пять неверных кодов подряд закрывают пульт на 15 минут; бот при этом работает.
  О каждом действии с пульта и о каждом закрытии бот пишет родителям.
- **Чего это не даёт.** Код из 4 цифр — короткий секрет: кто записал домашнюю сеть, может
  перебрать все варианты по одной записанной команде. Защита рассчитана на комнату,
  где пульт может потрогать любой, а не на взломщика в сети. Поэтому с пульта нельзя
  менять правила, устройства и лимиты, только паузу и время на сегодня.
- **Проверка.** `journalctl -u homesec | grep panel`; события `panel_action` и `panel_locked`
  в журнале (`event_log`).

## Health-check (быстрая проверка «всё ли живо»)

С любого устройства в сети:

```bash
ping -c2 192.168.88.1        # роутер
ping -c2 192.168.88.2        # малинка
curl -s -o /dev/null -w '%{http_code}\n' http://192.168.88.2:8000/login   # 200
nslookup google.com          # резолв через AdGuard
nslookup example.com 8.8.8.8 # АНТИ-ОБХОД: должен ответить (hairpin через AdGuard)
```

На Pi: `systemctl status homesec homesec-update.timer AdGuardHome`.
Логи панели: `journalctl -u homesec -f`. Деплой: `journalctl -u homesec-update -f`.

На MikroTik: `/ip firewall nat print where comment~"hs:"` — должно быть ровно
2 правила (hairpin DNS + force DNS -> AdGuard), оба активны.
Wi-Fi: `/interface wireless monitor wlan2 once` (свойству `running` не верить).

## Аварийный откат DNS (дом без интернета, виновата фильтрация)

Один шаг в терминале winbox/ssh MikroTik (файл заливается в Files один раз,
запускать можно повторно — он только set/disable, дублей не плодит):

```routeros
/import file-name=emergency-dns-rollback.rsc
```

Скрипт печатает 4 шага и **падает с понятной ошибкой, если DHCP-сеть не
нашлась** — молчаливого «всё хорошо» при неработающем откате больше нет.

То же руками, если файла на роутере нет:

```routeros
/ip firewall nat disable [find comment="hs: force DNS -> AdGuard"]
/ip firewall nat disable [find comment="hs: hairpin DNS"]
/ip dhcp-server network set [find comment=defconf] dns-server=192.168.88.1
/ip dhcp-server network set [find comment="hs: guest network"] dns-server=1.1.1.1,8.8.8.8
/ip dns set servers=1.1.1.1,8.8.8.8
/ip dns cache flush
```

⚠️ Селектор — **по comment, не по address**: `find address=192.168.88.0/24` на
RouterOS 7.23 не матчит IP-префикс, find возвращает пусто, а `set` по пустому
списку — тихий no-op (ловили в проде 2026-07-15). Гостевую сеть переводим на
публичный DNS, а не на роутер: гостям вход на роутер закрыт правилом
«hs: guest no router access».

Клиенты подхватят новый DNS при продлении аренды (до часа). Быстрее —
`/ip dhcp-server lease remove [find dynamic]` или переподключить Wi-Fi.

Обратно (малинка должна пинговаться!): импорт `mikrotik/enable-adguard.rsc` —
он сам проверяет пинг малинки и что dns-server реально записался.

## Частые операции

- **Обновить панель вручную, не дожидаясь таймера:** на Pi
  `sudo systemctl start homesec-update`.
- **Откатить панель на коммит:** `sudo git -C /opt/homesec reset --hard <sha>`
  (следующий tick таймера не перезатрёт: деплой сравнивает origin/main с меткой
  последнего успешного выката `/var/lib/homesec/deployed_sha`, а не с HEAD —
  для настоящего отката revert'ни коммит в main).
- **Заставить деплой перевыкатить тот же коммит** (например, после ручного
  reset или сломанного venv): `sudo rm /var/lib/homesec/deployed_sha` — ближайший
  тик поставит зависимости, сбросит дерево на origin/main и перезапустит сервисы.
- **Понять, доехал ли деплой:** `cat /var/lib/homesec/deployed_sha` —
  метка пишется ПОСЛЕДНЕЙ, только после успешных pip + рестартов. Если она
  отстаёт от origin/main, деплой падает и ретраится каждую минуту:
  `journalctl -u homesec-update -n 50`.
- **Посмотреть, что панель делает с роутером:** таблица «Журнал» в панели
  или `/ip firewall address-list print where list~"hs"` на MikroTik.
- **Перезапуск всего на Pi:** `sudo systemctl restart AdGuardHome homesec`.

## Страница «время вышло» и портал (опционально)

Чтобы заблокированные видели причину вместо «сломавшегося интернета»:

1. Залить `mikrotik/enable-block-page.rsc` на роутер (Winbox → Files).
2. Проверить, что дублей нет: `/ip firewall nat print where comment~"hs:"`.
3. `/import file-name=enable-block-page.rsc` — скрипт сам откажется от
   повторного импорта.
4. Проверка: с заблокированного устройства открыть любой `http://`-сайт
   (не https) — должна показаться страница HomeSec. Прямой адрес страницы:
   `http://192.168.88.2:8000/blocked`.

Перехватывается только HTTP; https-сайты у заблокированных просто не
открываются (осознанное ограничение, без подмены сертификатов).

Скрипт ставит два dst-nat-перехвата и hairpin masquerade
(`hs: block page hairpin`) — без него ответ панели приходит клиенту
«с неожиданного источника» и страница не открывается (выстраданное
правило №3). Masquerade скрывает от панели IP клиента, поэтому на
перехваченный запрос панель отвечает редиректом на `HS_PANEL_LAN_URL`
(по умолчанию `http://192.168.88.2:8000`) — прямое соединение приходит
уже с настоящим IP и показывает персональную причину блокировки.

Правило для портала неизвестных (`hs: block page (unknown portal)`) создаётся
ВЫКЛЮЧЕННЫМ — включать только вместе с `HS_BLOCK_UNKNOWN=true` в `.env`,
иначе оно заворачивает HTTP незаблокированных «неизвестных» устройств.
Включать СТРОГО парой с mangle-меткой (иначе перехват без hairpin не работает):

```routeros
/ip firewall mangle enable [find comment="hs: mark block page (unknown)"]
/ip firewall nat enable [find comment="hs: block page (unknown portal)"]
```

На роутере, импортировавшем скрипт ДО появления mangle-правила для unknown
(прод 2026-07-14), перед включением добавить метку руками:

```routeros
/ip firewall mangle add chain=prerouting action=mark-connection new-connection-mark=hs-blockpage protocol=tcp dst-port=80 src-address-list=hs-unknown dst-address=!192.168.88.2 passthrough=yes comment="hs: mark block page (unknown)"
```

Откат: `/ip firewall nat disable [find comment~"hs: block page"]` и
`/ip firewall filter disable [find comment~"hs: allow block page"]`.

## Инциденты, которые уже случались (и их следы)

1. «Нет интернета» после включения контроля → малинка не была на 88.2 /
   не отвечала. Теперь force-DNS включается только скриптом с проверкой пинга.
2. YouTube не открывался при живом google → hairpin-проблема dst-nat в одной
   подсети («reply from unexpected source»). Решение — mark + masquerade, уже в базе.
3. AdGuard отвечал `dns server failure` → его upstream (1.1.1.1) резался нашим
   же DoH-правилом. Теперь DoH блокируется только на 443 и Pi исключена из списков.
4. Wi-Fi «подключается и отваливается» (unicast key exchange timeout) →
   рассинхрон RouterBOOT 7.11 vs RouterOS 7.23.2. `/system routerboard upgrade`.
5. 5ГГц «не появляется» → DFS-канал в radar-detecting. Фикс: frequency=5180.

Бэкап конфига роутера до обновления firmware: файлы `homesec-backup-preupgrade.rsc`
и `homesec-preupgrade.backup` лежат на самом MikroTik (Files).

## Чего НЕ делать

- Не включать `hs: force DNS` при недоступной малинке (весь дом без DNS).
- Не добавлять 192.168.88.2 в hs-managed/hs-blocked руками.
- Не импортировать `.rsc` повторно «на всякий случай» — будут дубли правил.
- Не менять firewall-правила из панели/кода — код управляет только списками
  `hs-*` и очередями `hs-dev-*`, правила принадлежат `.rsc`-скриптам.
- Не пушить в `main` непроверенное — это прод-деплой в течение минуты.

## Резервная копия базы и внешний контроль

Ночью таймер на ПК забирает с Pi снимок базы, проверяет `PRAGMA integrity_check`
и хранит последние 30 копий в `/data/backups/homesec`. Снимок делается через
`VACUUM INTO`: он согласован и безопасен для живой базы в WAL
([документация SQLite](https://www.sqlite.org/lang_vacuum.html)). Если ПК ночью
выключен, копия снимется при следующем включении (`Persistent=true`).

Установка на ПК, один раз:

```bash
ssh-copy-id znz@192.168.88.2
mkdir -p ~/.config/systemd/user
cp ~/projects/homesec/deploy/pc/homesec-db-backup.* ~/.config/systemd/user/
systemctl --user daemon-reload
systemctl --user enable --now homesec-db-backup.timer
loginctl enable-linger "$USER"
```

Проверка и восстановление:

```bash
systemctl --user start homesec-db-backup.service
journalctl --user -u homesec-db-backup.service -n 20
ls -l /data/backups/homesec
```

Тот же запуск сохраняет конфигурацию роутера в `router-*.rsc`. Её выгружает
пользователь роутера `hs-backup`: группа с правами только `ssh,read`, вход
только с ПК (192.168.88.241) по его SSH-ключу. Паролей и ключей Wi-Fi в
выгрузке нет (нет права `sensitive`), токен бота из скриптов заменяется на
`<telegram-bot-token>`. При восстановлении роутера их нужно вписать заново.
`HOMESEC_ROUTER_HOST=` (пустое значение) отключает эту часть.

Для восстановления базы остановить `homesec` и `homesec-bot`, удалить на Pi файлы
`homesec.db-wal` и `homesec.db-shm`, заменить `homesec.db` копией и запустить
службы снова.

Внешний контроль — две проверки на [Healthchecks.io](https://healthchecks.io/docs/http_api/):

| Проверка | Период / запас | Где задаётся URL |
|---|---|---|
| Pi жив | 5 минут / 10 минут | `HS_HEALTHCHECK_URL` в `/opt/homesec/backend/.env`, затем рестарт `homesec` |
| Копия снята | 1 день / 12 часов | `HOMESEC_BACKUP_HC_URL` в `~/.config/homesec-backup.env` на ПК |

Пустой URL отключает проверку. URL проверок — секреты, в git их не класть.

## Сетевой экран и SSH на Pi

С 13 ноября 2026 Pi принимает входящие соединения только на нужных портах (`deploy/pi/nftables.conf` → `/etc/nftables.conf`, служба `nftables`):

- DNS 53: со всех адресов;
- панель 8000: из домашней сети и гостевой 192.168.90.0/24, туда же роутер отправляет заблокированные устройства;
- SSH 22 и админка AdGuard 3000: только из домашней сети.

SSH пускает только по ключу (`deploy/pi/ssh-keys-only.conf` → `/etc/ssh/sshd_config.d/10-keys-only.conf`). Ключ этого компьютера уже добавлен. Новый ключ кладётся в `~znz/.ssh/authorized_keys` с компьютера, у которого доступ уже есть.

Менять правила безопасно так: сначала поставить автоматический откат, потом применить, проверить и снять откат.

```bash
sudo systemd-run --unit=hs-fw-revert --on-active=10min /bin/sh -c "nft flush ruleset"
sudo install -m 644 nftables.conf /etc/nftables.conf && sudo systemctl restart nftables
# проверить ssh, DNS, панель с другого устройства, затем:
sudo systemctl stop hs-fw-revert.timer
```

Без доступа по сети: клавиатура и монитор к Pi, затем `sudo nft flush ruleset`.
