# AGENTS.md — инструкция для AI-агентов

Здесь всё, что нужно агенту (Claude Code и др.), чтобы **разрабатывать** этот проект.
Если нужно только **управлять консолью** (снимки экрана, нажатия), читай [AGENT_CONNECT.md](AGENT_CONNECT.md).

## Что это

Удалённая игра на PS5 из браузера: видео/звук с консоли идут через сервер в браузер, нажатия идут обратно.

```
PS5 ──Remote Play (LAN)── agent/agent.py (домашний ПК, Windows) ──WSS──▶ server/relay.py (VPS) ──WebRTC (RTP/UDP)──▶ браузеры
                                                                                       ◀──WSS/HTTPS── (ввод, сигналинг, запасной путь видео), API
```

| Часть | Файл | Что делает |
|---|---|---|
| Мост | `agent/agent.py` | pyremoteplay-сессия с PS5; H.264/Opus пересылает **без перекодирования**; применяет ввод; снимки JPEG; пресеты качества |
| Импорт регистрации | `agent/import_chiaki.py` | берёт ключи регистрации PS5 из реестра chiaki-ng → `agent/console.json` |
| Relay | `server/relay.py` | aiohttp: логин (имя+пароль, отдельный пароль админа), сессии, роли, очередь на игру, AFK, админка, журнал, контроль задержки, HTTP API |
| WebRTC | `server/rtc.py` | доставка видео/звука браузерам по RTP/UDP через aiortc **без перекодирования**: PLI→IDR у PS5, NACK-повторы, порты 40000–40099/udp |
| Сайт | `server/static/*` | WebRTC-приём (основной путь) и WebCodecs-декодер (запасной путь по WebSocket), клавиатура (переназначаемая), мышь, Gamepad API, экранный геймпад, админка |
| CLI | `tools/ps5.py` | статус / снимок / нажатия через API |
| Деплой | `deploy/*` | nginx, systemd-служба relay, таймер продления сертификатов |
| Тесты | `tests/*` | `fake_agent.py` — поддельный мост (синтетическое H.264/Opus со штрихкодом времени, IDR по запросу через 1 с); `webrtc_test.py` — WebRTC vs WebSocket в настоящем браузере, задержка и подвисания, с потерями через `tc netem`; `slow_viewer.py` — имитация плохого интернета; `queue_test.py` — два игрока и очередь; `autoplay_test.py` — автодоступ, отзыв доступа, история |
| Управление системой | `tools/control.ps1`, `start.bat`/`stop.bat`/`status.bat` | запуск/остановка моста и службы сервера, статус; ярлыки «PS5 — …» на рабочем столе |

## Протокол (кратко)

- Бинарные кадры agent→relay→browser: `[type:1][flags:1][ts:uint32 BE, мс][payload]`;
  `type` 1 = видео (Annex-B H.264, `flags&1` = ключевой кадр, SPS/PPS перед каждым IDR), 2 = Opus, 3 = снимок JPEG (ответ на запрос).
- JSON relay→agent: `start`, `stop`, `keyframe`, `btn`, `stick`, `snapshot`, `quality`, `wake`, `standby`.
- JSON browser→relay: `hello {acks, rtc}`, `ack {ts}` (каждые 100 мс), `btn`, `stick`, `ping`, `keyframe`, `want_play`, `give_up`,
  `active`, `quality`, `wake`, `standby`, `admin {action…}`, `rtc_offer {sdp}`, `media {via: rtc|ws}`.
- JSON relay→browser: `status` (+`webrtc`), `pong` (+`via`, `rtc {state, rtt, loss, nacks, pli}`), `you` (роль, место в очереди),
  `admin_state`, `log`, `congestion`, `afk`, `kicked`, `rtc_answer {sdp}`, `rtc_error {error}`, `rtc_state {state}`.
- Видео/звук браузеру: по WebRTC (см. ниже), если страница сказала `hello {rtc: true}` и соединение поднялось;
  иначе — те же бинарные кадры по WebSocket. Ввод всегда идёт по WebSocket.
- Ключевой кадр по запросу: Takion `IDRREQUEST` (приходит примерно через 1 с). Без него новый зритель посреди трансляции не увидит картинку.
- Контроль задержки: relay считает, сколько ждёт самый старый неподтверждённый кадр; больше 700 мс → перестаёт слать
  дельта-кадры, при догоне (меньше 200 мс) → новый ключевой кадр. Браузер на сигнал `congestion` может сам снизить качество.

## WebRTC (основной путь видео)

**Зачем.** По WebSocket (TCP) одна потерянная пачка задерживает всё, что идёт за ней (head-of-line blocking), и на мобильном
интернете или VPN картинка замирает на секунды. По RTP/UDP потеря стоит одного пакета: браузер просит его повторить (NACK),
а если кадр всё равно битый — просит ключевой кадр (PLI/FIR). Relay превращает PLI в Takion `IDRREQUEST` у PS5
(`Hub.ask_keyframe_rtc`: один запрос, пока IDR в пути): PS5 сама ключевые кадры не шлёт, без этого картинка не восстановится.

**Почему aiortc внутри relay, а не mediamtx / Pion.** Relay уже решает, кто смотрит (пароль, одобрение, кик, бан), сигналинг
идёт по тому же WebSocket, а PLI нужно довести до PS5 — во внешнем медиасервере это пришлось бы прокидывать отдельным каналом
(mediamtx PLI к источнику не пробрасывает). Перекодирования нет: кадры H.264 и пакеты Opus отдаются aiortc готовыми
`av.Packet`, он только режет их на RTP (FU-A/STAP-A), шифрует (SRTP) и повторяет по NACK. Цена — Python на каждый RTP-пакет
(~1000 пакетов/с на зрителя при 10 Мбит/с), замеры CPU — в PR и ниже.

**Сеть.** У сервера публичный IP, поэтому STUN/TURN не нужны. Relay даёт ICE-кандидатов только на своих публичных адресах
(`rtc_ips` в `config.json`, по умолчанию — все глобальные адреса машины) и только в диапазоне `rtc_ports` (по умолчанию
40000–40099/udp, открыт в ufw). Браузер за NAT/VPN шлёт на этот адрес ICE-проверки, сервер узнаёт его настоящий адрес из них
(peer-reflexive). mDNS-кандидаты браузера (`*.local`) и `a=end-of-candidates` сервер вырезает из offer (`rtc.clean_offer`), иначе
aioice сдаётся раньше, чем придут проверки. TURN помог бы только там, где UDP закрыт, но он ретранслирует по TCP/TLS и вернул бы
ту же проблему — такие зрители просто остаются на WebSocket.

**Как страница выбирает путь** (`app.js`, раздел WebRTC): при подключении шлёт `hello {rtc: true}` (relay перестаёт слать медиа
в сокет), создаёт `RTCPeerConnection` (recvonly видео+аудио, только H.264), ждёт сбора кандидатов, шлёт `rtc_offer`. Как только
декодирован первый кадр — показывает `<video>` и шлёт `media {via: rtc}`. Переход на WebSocket (`media {via: ws}`, relay сразу
просит IDR): нет соединения за 10 с, нет картинки через 8 с после соединения (когда трансляция идёт), `rtc_error`
(WebRTC выключен / сервер занят / нет общего кодека). Если работавший WebRTC оборвался — картинка временно по WebSocket и до
3 попыток переподключить WebRTC. Страховка на сервере: если сокетная копия выключена, а WebRTC не поднялся за 20 с —
relay сам возвращает медиа в WebSocket. Выбор пользователя — ⚙ → «Доставка видео» (`localStorage.mediaVia`).

**Подробности `rtc.py`** (версии aiortc 1.15.0 / aioice 0.10.2 закреплены в `server/requirements.txt`, хуки — в `rtc.setup()`):
- видео-кодеки aiortc заменены на H.264 с профилями Main/CB/B/High (PS5 шлёт Main 4.0; профиль в SDP для декодера лишь метка);
- `RTP_HISTORY_SIZE` 128 → 1024 пакетов (≈1 с для повторов на 10 Мбит/с), `PACKET_MAX` 1300 → 1200 байт (влезает в MTU VPN 1280+);
- сбор host-кандидатов заменён своим: те же сокеты, но в диапазоне портов; STUN/TURN на сервере не используются;
- `Pacer`: ключевой кадр (100–200 КБ) уходит не одной пачкой, а потоком не быстрее 3× битрейта (мин. 15 Мбит/с), звук не задерживается;
- `Clock`: RTP-время видео из дельт меток моста (переживает перезапуск моста), звука — по числу сэмплов из TOC Opus;
- аудио и видео в разных MediaStream — браузер не делает lip-sync (он добавлял бы задержку; по WebSocket синхронизации тоже нет);
- `getStats` раз в 2 с: RTT и потери из RTCP → админка (`via`, `rtc`), `pong`, подсказка `congestion` при потерях ≥ 8 %.
- Повторы по NACK: каждый пакет не больше 2 раз и не больше ½ битрейта на повторы. Без этого на канале уже битрейта
  повторы забивали его окончательно (в тесте 190 тыс. повторов и 0,5 к/с).
- Без aiortc (или `"webrtc": false` в `config.json`) relay работает как раньше, только по WebSocket.

**Узкий канал.** Битрейт PS5 для одного зрителя не снизить (без перекодирования), поэтому если канал уже видео, по WebRTC
теряется большая часть пакетов. Страница это замечает (меньше 8 к/с при потерях > 20 % 6 с подряд), переходит на WebSocket
(там TCP и сброс кадров на сервере дают хоть какую-то картинку) и предлагает снизить качество; после смены качества снова
пробует WebRTC.

**Замеры** (`tests/webrtc_test.py`, relay в WSL, поддельный мост 720p60 8 Мбит/с, Chrome; задержка — от отправки кадра мостом
до показа, p50 / p95; подвисание — пауза между кадрами > 250 мс; 40 с на замер):

| Канал (`tc netem`) | WebRTC | WebSocket |
|---|---|---|
| без потерь | 25 / 32 мс, 0 подвисаний | 11 / 15 мс, 0 |
| `delay 40ms loss 1%` | 79 / 99 мс, 0 | 469 / 1074 мс, 13 (всего 15,5 с) |
| `delay 60ms loss 3%` | 124 / 145 мс, 1 (1,2 с) | 1797 / 4470 мс, 19 (13,7 с) |
| пачечные потери `delay 40ms loss gemodel 1% 30% 50% 0%` | 83 / 98 мс, 0 | 459 / 1226 мс, 12 (14,5 с) |
| обрыв на 2 с (`--blackout 2`) поверх 1 % | картинка вернулась через 1,6 с | через 4,3 с |
| `delay 30ms rate 12mbit` | 83 / 92 мс, 0 | 57 / 67 мс, 0 |
| `delay 30ms rate 6mbit` (уже видео) | → сам ушёл на WebSocket за ~6 с | 783 / 1476 мс, 7 (8 с) |

Нагрузка relay (WSL, одно ядро десктопа): один зритель по WebRTC ≈ 10 % ядра, по WebSocket ≈ 3–4 %, RSS ≈ 85 МБ.
На 1 vCPU сервера ждать ~10–15 % на WebRTC-зрителя. Диск: aiortc + PyAV ≈ 120 МБ.

## Локальный запуск и тесты

```bash
cd ps5-remote
# relay локально (берёт server/config.json; host 127.0.0.1, port 8770)
cd server && ../.venv/Scripts/python -u relay.py
# мост на локальный relay (в другом окне); PS5 держит только ОДНУ Remote Play сессию — сначала останови рабочий мост
cd agent && PS5_RELAY=ws://127.0.0.1:8770/ws/agent ../.venv/Scripts/python -u agent.py
# API локально
PS5_BASE=http://127.0.0.1:8770/ ./.venv/Scripts/python tools/ps5.py shot
# тесты (нужен запущенный локальный relay; пароль — вторая строка ПАРОЛЬ_ОТ_САЙТА.txt)
./.venv/Scripts/python tests/queue_test.py ПАРОЛЬ_ОТ_САЙТА.txt
./.venv/Scripts/python tests/slow_viewer.py ПАРОЛЬ_ОТ_САЙТА.txt
```

В браузере `http://localhost:8770` — защищённый контекст, WebCodecs работают. Cookie `Secure`, поэтому скрипты
передают её вручную (см. тесты).

### Тест WebRTC

aiortc 1.15 требует `av<18`, а мост сидит в `.venv` на av 18 — для relay с WebRTC заведи отдельное окружение, `.venv` не трогай:

```bash
python -m venv .venv-relay && .venv-relay/Scripts/python -m pip install -r server/requirements.txt
# relay: кандидат на loopback, чтобы браузер на этой же машине достучался по UDP
cd server && PS5_RTC_IPS=127.0.0.1 ../.venv-relay/Scripts/python -u relay.py
# поддельный мост (PS5 не нужен; звук — тишина, --beep для тона)
.venv-relay/Scripts/python -u tests/fake_agent.py
# Chrome/Edge/Firefox без окна: оба пути, задержка и подвисания
.venv-relay/Scripts/python tests/webrtc_test.py ПАРОЛЬ_ОТ_САЙТА.txt --via both --secs 40 [--browser firefox]
```

Firefox отдаёт ICE-кандидатом только интерфейс маршрута по умолчанию (не loopback; на ПК с VPN это адрес туннеля) —
для локального теста добавь его: `PS5_RTC_IPS=127.0.0.1,<адрес>`. На реальном сервере это не нужно.

**Плохой канал (честное сравнение TCP и UDP).** Потери нужно вносить в ядре, чтобы TCP по-настоящему их переживал.
Для этого relay запускается в WSL (Ubuntu, сеть в режиме mirrored: Windows видит его на `127.0.0.1`), мост и браузер — в Windows,
а `tc netem` на `loopback0` в WSL портит всё, что relay шлёт браузеру, одинаково для WebSocket и WebRTC:

```bash
wsl -d Ubuntu -u root -- sh -c 'python3 -m venv /root/ps5venv && /root/ps5venv/bin/pip install -r "<repo в /mnt/c/...>/server/requirements.txt"'
wsl -d Ubuntu -u root -- sh -c 'cd "<repo>/server" && PS5_RTC_IPS=127.0.0.1 /root/ps5venv/bin/python -u relay.py'
.venv-relay/Scripts/python -u tests/fake_agent.py
.venv-relay/Scripts/python tests/webrtc_test.py ПАРОЛЬ_ОТ_САЙТА.txt --netem "loss 2% delay 40ms 10ms"
```

`--netem` сам ставит и снимает `tc qdisc` (через `wsl -u root`). Из Git Bash ставь `MSYS_NO_PATHCONV=1`, иначе пути `/mnt/...` портятся.

На Windows запускай relay и мост через `Start-Process` (PowerShell), а не `cmd &` из Git Bash: фоновые задачи
оболочки убивают дочерние процессы.

## Деплой relay

Сервер в примерах — `user@203.0.113.10` (нужны права root), код в `/opt/ps5-remote`, venv там же.

```bash
cd server && tar czf /tmp/ps5srv.tgz relay.py rtc.py requirements.txt static
scp /tmp/ps5srv.tgz user@203.0.113.10:/opt/ps5-remote/
ssh user@203.0.113.10 'cd /opt/ps5-remote && rm -rf static && tar xzf ps5srv.tgz && rm ps5srv.tgz && systemctl restart ps5-remote'
```

Один раз для WebRTC (не нужно, если `ufw status` показывает `40000:40099/udp`):

```bash
ssh user@203.0.113.10 '/opt/ps5-remote/venv/bin/pip install -r /opt/ps5-remote/requirements.txt'   # aiortc + PyAV, ~130 МБ
ssh user@203.0.113.10 "ufw allow 40000:40099/udp comment 'PS5 Remote WebRTC'"
scp deploy/ps5-remote.service user@203.0.113.10:/etc/systemd/system/ && ssh user@203.0.113.10 systemctl daemon-reload
```

Проверка после перезапуска: `journalctl -u ps5-remote | grep "WebRTC on"` (адреса и порты), в админке у зрителя «WebRTC».

`config.json` на сервере — копия `server/config.json` (права 600). Состояние на сервере: `sessions.json`,
`settings.json`, `events.jsonl` (журнал, ротация на 2 МБ). Логи: `journalctl -u ps5-remote -f`.
nginx: `/etc/nginx/sites-available/ps5-remote.conf`, порт 8443 (пример: `deploy/nginx-ps5-remote.conf`). Домен `ps5.example.com` замени на свой.
Сертификат продлевает `ps5-remote-cert.timer`, используя certbot в `/opt/ps5-remote/venv`.

## Запись, история, гео

- Мост пишет каждую трансляцию в `%USERPROFILE%\Videos\PS5 Remote\*.mkv` (класс `Recorder` в `agent.py`, PyAV-мультиплексирование
  H.264+Opus без перекодирования) и `.txt` с событиями. Relay шлёт мосту `{"type":"note"}` на события из `NOTE_EVENTS` и
  `{"type":"record","on":…}` при смене настройки. Квота: `recordings_max_gb`, `recordings_min_free_gb` в `agent/config.json`.
- Relay ведёт `users.json` (история по имени) и событие `played` в конце каждого «периода управления» (`Hub.sync_play`).
- Страна/провайдер — офлайн-базы DB-IP lite в `/opt/ps5-remote/geo/` (`maxminddb`), обновляются таймером
  `ps5-remote-geo.timer` 3-го числа каждого месяца. Атрибуция DB-IP (CC BY 4.0) показана в админке.

## Правила

- **Секреты не коммитить**: `agent/console.json`, `agent/config.json`, `server/config.json`, `tools/token.json`, `tools/control.json`,
  `ПАРОЛЬ_ОТ_САЙТА.txt` (всё в `.gitignore`). Перед коммитом проверь `git status`.
- Если на сервере работают и другие сервисы, меняй только своё (`/opt/ps5-remote`, `ps5-remote*.service/timer`, `ps5-remote.conf`).
- Перед перезапуском relay или моста проверь, не играет ли кто-то (`tools/ps5.py status` → `viewers`, или админка):
  перезапуск рвёт игру всем.
- Видео не перекодировать (у сервера 1 vCPU). Текст интерфейса — на русском.
- UDP-порты relay — только 40000–40099 (`rtc_ports`); при смене диапазона поправь правило ufw.
- Известные ограничения: Firefox на Android без WebCodecs по WebSocket не работает (попытка с MSE/jmuxer не заработала);
  по WebRTC может заработать, но не проверялось;
  L2/R2 только цифровые; смена качества = переподключение к PS5 (10–20 с).
