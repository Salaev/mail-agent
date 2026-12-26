# mail-agent — фоновый почтовый помощник для mail.ru на Raspberry Pi

Следит за почтой `your-email@mail.ru` по расписанию (Docker-контейнер `mail-agent` с циклом: `run` раз в час; ранее — systemd timer, см. «Откат на systemd»):
- классифицирует новые письма (правила + DeepSeek для пересказа/важности);
- о важных (importance ≥ 4 или category=important) присылает уведомление в Telegram (личный чат с `@your_bot`) и переносит письмо в папку `01_Важное`;
- дважды в день (09:00 и 19:00 МСК) присылает сводку: важное за период, «ждут ответа», рассылки;
- в тихие часы (23:00–08:00 МСК) уведомления откладываются до утра.

**Временные письма** (`options.ephemeral`): письма «Вход/Выход» от `moskvenok@mos.ru` (садик/школа) не считаются важными, не вызывают уведомлений, сразу переносятся в `04_Личное/Детский садик/Вход-выход` и автоматически удаляются в «Корзину» через 7 дней (`retention_days`).

**Авторазбор входящих** (`autoroute`): при `autoroute.enabled=true` новые письма автоматически раскладываются по папкам-категориям по правилам (порт классификатора: банки, заказы, госуслуги, ЖКХ, путешествия, машина, медицина, садик, дача, вакансии, переписка, …). Рассылки/промо/спам (`category` = `newsletter|promo|spam` или правило `06_Рассылки`) при `delete_newsletters=true` сразу удаляются в «Корзину»; папка «Спам» очищается в «Корзину» (`purge_spam`). Важные письма (importance ≥ 4) по-прежнему идут в `01_Важное` с уведомлением. Персональные списки (семья, школа, СНТ, свои адреса) задаются в `autoroute.self_addresses / personal_addresses / kindergarten_domains / dacha_addresses`.

Только стандартная библиотека Python 3.11+ — никаких pip-зависимостей.

## Архитектура

Диаграммы PlantUML (исходники в `docs/`):

**Развёртывание** — контейнеры, тома, монтирования, внешние интеграции (`docs/architecture.puml`):

![Архитектура](docs/architecture.png)

**Один проход `cmd_run`** — IMAP → классификация → БД → уведомления → дайджест → очистка (`docs/run-sequence.puml`):

![Проход агента](docs/run-sequence.png)

## Файлы на Pi (Docker-вариант)

| Путь | Что |
|---|---|
| `/opt/mail-agent/mail_agent.py` | весь код (копируется в образ при сборке) |
| `/opt/mail-agent/Dockerfile`, `docker-compose.yml` | сборка и запуск контейнера |
| `/etc/mail-agent/config.json` | настройки и секреты (chmod 600), монтируется в контейнер `:ro` |
| Docker-том `mail-agent-data` → `/var/lib/mail-agent` | SQLite-состояние (UID, письма, уведомления) |
| `/etc/systemd/system/mail-agent.service`, `mail-agent.timer` | старая установка (отключена, оставлена для отката) |

## Второй ящик (Яндекс)

Агент поддерживает несколько ящиков: для второго запускается ещё один контейнер с тем же образом (`mail-agent:local`), своим конфигом и томом состояния. Особенности конфига для Яндекс.Почты:
- `imap.host: "imap.yandex.ru"`, `imap.user`, `imap.password` — **пароль приложения** (в Яндекс ID → Безопасность → Пароли приложений; в Почте должен быть включён IMAP);
- `imap.sent: "Отправленные"`, `imap.trash: "Удаленные"`, `imap.spam: "Спам"`;
- `imap.separator: "|"` — разделитель иерархии папок в IMAP Яндекса (внутри агента пути категорий вида `03_Финансы и покупки/Заказы` автоматически превращаются в `03_Финансы и покупки|Заказы`);
- `label: "имя@yandex.ru"` — подпись в заголовке дайджеста, чтобы отличать сводки разных ящиков;
- `autoroute.self_addresses` и `autoroute.personal_addresses` — свои адреса и близкие для этого ящика.

Пример второго контейнера: `/opt/mail-agent-yandex/docker-compose.yml` (`container_name: mail-agent-yandex`, конфиг `/etc/mail-agent-yandex/config.json` монтируется в `/etc/mail-agent:ro`, том `mail-agent-yandex-data` → `/var/lib/mail-agent`).

## Docker

```bash
cd /opt/mail-agent
sudo docker compose build            # собрать образ mail-agent:local (python:3.13-slim + tzdata)
sudo docker compose up -d            # запуск: контейнер mail-agent, restart unless-stopped
docker logs -f mail-agent            # логи (loop: старт, run раз в час, следующий запуск ...)
sudo docker compose ps               # статус

# разовые команды внутри контейнера (та же БД и конфиг)
sudo docker compose run --rm mail-agent run --dry-run
sudo docker compose run --rm mail-agent digest --dry-run
sudo docker compose run --rm mail-agent status
sudo docker compose run --rm mail-agent test-telegram
sudo docker compose exec mail-agent python3 /opt/mail-agent/mail_agent.py run   # запустить проход сейчас

# обновление кода
#   (локально) deploy_pi.js put mail_agent.py /opt/mail-agent/mail_agent.py 755
sudo docker compose up -d --build    # том mail-agent-data сохраняется

# бэкап БД из тома
sudo docker run --rm --entrypoint sh -v mail-agent-data:/data -v /tmp:/backup mail-agent:local -c 'cp /data/state.db /backup/state-backup.db'

# посмотреть содержимое тома
sudo docker run --rm --entrypoint ls -v mail-agent-data:/data mail-agent:local -la /data
```

Контейнер работает от root внутри: читает хостовый `/etc/mail-agent/config.json` (600 root) и пишет в том. Секреты в образ не попадают.

### Перенос существующей БД с хоста в том (однократно)

```bash
sudo docker run --rm --entrypoint sh -v mail-agent-data:/data -v /var/lib/mail-agent:/hostdb:ro mail-agent:local \
  -c 'cp -a /hostdb/state.db /data/state.db && chmod 600 /data/state.db'
```

### Откат на systemd

```bash
sudo docker compose down
# при необходимости вернуть свежую БД из тома на хост:
sudo docker run --rm --entrypoint sh -v mail-agent-data:/data -v /var/lib/mail-agent:/hostdb mail-agent:local -c 'cp -a /data/state.db /hostdb/state.db'
sudo systemctl enable --now mail-agent.timer
```

## Команды на Pi

```bash
python3 /opt/mail-agent/mail_agent.py run --dry-run   # проверка без записи/отправки
python3 /opt/mail-agent/mail_agent.py run             # обычный проход (так запускает timer)
python3 /opt/mail-agent/mail_agent.py digest --dry-run # превью сводки
python3 /opt/mail-agent/mail_agent.py digest          # отправить сводку сейчас
python3 /opt/mail-agent/mail_agent.py test-telegram   # тестовое сообщение в Telegram
python3 /opt/mail-agent/mail_agent.py status          # состояние БД
python3 /opt/mail-agent/mail_agent.py loop            # постоянный цикл: run раз в час (так работает Docker)

systemctl list-timers | grep mail-agent
journalctl -u mail-agent -n 50 --no-pager
```

## Установка (с Windows-машины)

```bash
# 1. пакет ssh2 для деплоя
mkdir -p ~/.sshpi && cd ~/.sshpi && npm init -y && npm i ssh2

# 2. проверка Pi (SSH: user@<ip-адрес Pi>, в Git Bash задать MSYS_NO_PATHCONV=1)
PI_HOST=<ip-адрес Pi> PI_USER=<логин SSH> PI_PASS='<пароль SSH>' node deploy/deploy_pi.js check

# 3. конфиг с секретами собирается отдельно (см. config.example.json) и загружается:
PI_PASS='...' node deploy/deploy_pi.js put config.tmp.json /etc/mail-agent/config.json 600

# 4. файлы агента
PI_PASS='...' node deploy/deploy_pi.js put mail_agent.py /opt/mail-agent/mail_agent.py 755
... и т.д., затем install.sh
```

> В Docker-варианте на Pi лежат `/opt/mail-agent/{mail_agent.py,Dockerfile,docker-compose.yml}`, конфиг — `/etc/mail-agent/config.json` (монтируется в контейнер `:ro`), БД — в томе `mail-agent-data`.

## Первый запуск

1. `run --dry-run` — убедиться, что IMAP читается и ошибок нет.
2. `test-telegram` — проверить, что сообщение дошло в личный чат с ботом.
3. `run` — установит baseline (запомнит текущий UID, заполнит БД письмами за 14 дней без уведомлений).
4. Docker-вариант: `sudo docker compose up -d` в `/opt/mail-agent`; откат на systemd: `systemctl enable --now mail-agent.timer`.
